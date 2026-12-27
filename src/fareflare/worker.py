"""Bounded scheduled work. Durable state, not this process, owns retries."""

from __future__ import annotations

import argparse
import time
from collections import Counter
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from typing import cast

from fareflare.contracts import DeliverySink, PriceProvider
from fareflare.service import CollectionBatch, MonitoringService
from fareflare.sources import GOOGLE, SKIPLAGGED, Source

# Skiplagged limits the requests a minute without saying to how many. It has turned away
# the eleventh of a few seconds, so a run, which can come every minute, sends at most
# eight: two to open the conversation and one for each search.
FARE_SEARCHES = 6
# No search starts after this long, so that even one that takes all the time it may
# (``skiplagged.SEARCH_SECONDS``) is over while a browser check can still start.
FARE_SECONDS = 15
# A run may search this long before a flight's time and no longer, however far apart the
# runs are: a search made too soon after the last one gets its answer again (``sources``).
FARE_EARLY_SECONDS = 30
# A browser check may take this long, so none starts with less of the run left.
BROWSER_SECONDS = 120
BROWSER_COUNTS = ("browser_launches", "browser_reuses", "browser_restarts", "page_reloads")


def add_period_option(parser: argparse.ArgumentParser) -> None:
    """The option of a worker command that says how often the command is scheduled."""
    parser.add_argument(
        "--period",
        type=int,
        default=0,
        metavar="SECONDS",
        help=(
            "Seconds between runs when this command is scheduled, so each check goes to "
            "the run nearest its time; leave it out for a run made by hand"
        ),
    )


class Worker:
    def __init__(
        self,
        service: MonitoringService,
        provider: PriceProvider,
        sink: DeliverySink | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        *,
        fares: PriceProvider | None = None,
    ):
        """``fares`` prices Skiplagged's flights and ``provider`` Google's. Without
        ``fares`` every flight is ``provider``'s."""
        self.service, self.provider, self.sink, self.monotonic = service, provider, sink, monotonic
        self.fares = fares

    def tick(
        self, max_targets: int = 1, budget_seconds: int = 150, period_seconds: int = 0
    ) -> dict:
        """One bounded run.

        ``max_targets`` limits the flights checked in a browser. ``period_seconds`` is
        the time between runs when they are scheduled, and 0 for a run made by hand: it
        lets each check go to the run nearest its time.
        """
        if not (
            1 <= max_targets <= 20 and 1 <= budget_seconds <= 900 and 0 <= period_seconds <= 3600
        ):
            raise ValueError("Invalid worker budget")
        started = self.monotonic()
        counts = {
            "collected": 0,
            "failed": 0,
            "skipped": 0,
            "events_processed": 0,
            "alerts_sent": 0,
            "alerts_suppressed": 0,
            "notices_sent": 0,
            "shadow": self.sink is None,
            **dict.fromkeys(BROWSER_COUNTS, 0),
        }
        event_ids, codes = [], Counter()

        def time_left() -> bool:
            """Whether one more message can be sent before the run has to end."""
            return self.monotonic() - started < budget_seconds - 12

        # The status page judges each source by its own checks: one that answers must not
        # hide one that does not.
        counts["sources"] = {}

        def collect(
            prices: PriceProvider, source: Source | None, limit: int, seconds: int, early: int
        ) -> CollectionBatch:
            # Batching is an explicit provider capability; ordinary providers retain
            # their collect-only contract. The scope closes before dispatch/delivery.
            batch_factory = getattr(type(prices), "batch", None)
            scope = (
                cast(AbstractContextManager[PriceProvider], batch_factory(prices))
                if callable(batch_factory)
                else nullcontext(prices)
            )
            with scope as provider:
                # Discover candidates once, then reserve a full collection's budget
                # before each one. A stale index head cannot consume the whole batch.
                batch = self.service.collect_batch(
                    provider,
                    limit=limit,
                    source=source,
                    early_seconds=early,
                    should_continue=lambda: self.monotonic() - started <= seconds,
                )
                if callable(batch_factory):
                    for name in BROWSER_COUNTS:
                        counts[name] += getattr(provider, name, 0)
            event_ids.extend(batch.event_ids)
            for key, value in batch.counts.items():
                counts[key] += value
            waited = batch.challenge_wait_seconds or batch.outage_wait_seconds
            counts["sources"][(source or GOOGLE).name] = {
                "collected": batch.counts["collected"],
                "failed": batch.counts["failed"],
                # Runs in which the source made its flights wait. In an outage that is also
                # the one that checks a single flight, to see whether it is over.
                "held": int(waited > 0 or batch.outage_probe),
            }
            codes.update(batch.failure_codes)
            return batch

        early = period_seconds // 2
        if self.fares is not None:
            early_search = min(early, FARE_EARLY_SECONDS)
            fares = collect(self.fares, SKIPLAGGED, FARE_SEARCHES, FARE_SECONDS, early_search)
            counts["limit_wait_seconds"] = fares.challenge_wait_seconds
        batch = collect(
            self.provider,
            GOOGLE if self.fares else None,
            max_targets,
            budget_seconds - BROWSER_SECONDS,
            early,
        )
        counts["challenge_wait_seconds"] = batch.challenge_wait_seconds
        counts["outage_wait_seconds"] = batch.outage_wait_seconds
        counts["outage_probe"] = batch.outage_probe
        # Finite codes only: this is what tells an operator why checks failed.
        counts["failure_codes"] = dict(codes)
        events = self.service.process_event_batch(limit=100, event_ids=tuple(event_ids))
        counts["events_processed"] = events.processed
        # An alert that is sent lets the next one of its flight go, so look again until
        # nothing is left. One that fails is due later and does not end the run.
        delivered = "alerts_suppressed" if self.sink is None else "alerts_sent"
        while time_left():
            run = self.service.outbox.deliver(
                self.sink,
                force_suppress=self.sink is None,
                delivery_ids=events.delivery_ids,
                should_continue=time_left,
            )
            counts[delivered] += run.sent
            if not run.handled:
                break
        # Diagnostics are optional extras: price alerts above always go first.
        if self.sink is not None:
            counts["notices_sent"] = self.service.deliver_notices(
                self.sink,
                limit=10,
                should_continue=time_left,
            )
        counts["runtime_ms"] = int((self.monotonic() - started) * 1000)
        return counts
