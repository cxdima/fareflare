"""Deterministic alert rules. Monetary amounts are integer minor units."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

# A fall of this much from the highest price since the last alert is worth telling, also
# when the price has been lower before.
BIG_DROP_PERCENT = 7


@dataclass(frozen=True)
class AlertPolicy:
    kind: Literal["new_low", "below_price"] = "new_low"
    min_drop_minor: int = 0
    threshold_minor: int | None = None
    notify_rebounds: bool = False

    def __post_init__(self):
        if type(self.notify_rebounds) is not bool:
            raise ValueError("Rebound preference must be a boolean")
        if self.kind not in ("new_low", "below_price"):
            raise ValueError("Unsupported alert policy")
        if type(self.min_drop_minor) is not int or self.min_drop_minor < 0:
            raise ValueError("Minimum drop must be a nonnegative integer")
        if self.kind == "below_price" and (
            type(self.threshold_minor) is not int or self.threshold_minor <= 0
        ):
            raise ValueError("A positive threshold is required")


def alert_baseline(state: dict, amount: int) -> int:
    """The price a minimum drop is measured from: the last one an alert was queued for,
    or the first one recorded. For state that names neither, the low stands in."""
    return state.get("last_alert_minor", state.get("low_minor", amount))


def recent_high(state: dict, amount: int) -> int:
    """The highest price since the last alert, this one included."""
    return max(state.get("high_minor", state.get("price_minor", amount)), amount)


def _announced(state: dict, target: int) -> bool:
    """Whether an alert has said that the price is at or below this target, and the price
    has stayed there since."""
    if "target_reached_minor" in state:
        return state["target_reached_minor"] == target
    # State from earlier releases does not name the target. Its last alert at or below
    # it, with the price still there, is taken for the one that announced it.
    return max(state.get("last_alert_minor", target + 1), state.get("price_minor", 0)) <= target


def evaluate(policy: AlertPolicy, state: dict, amount: int) -> tuple[dict, str | None]:
    """Advance observed state; an alert baseline advances only on a queued event.

    Small successive new lows accumulate against the last queued alert. A target alerts
    once when the price is at or below it, and again after a price above it or a change
    of target. Without a target, a big drop alerts even when it is no new low. A durable outbox is responsible for delivery; a provider failure never
    calls this rule.
    """
    if type(amount) is not int or amount <= 0:
        raise ValueError("Price must be a positive integer in minor units")
    low = state.get("low_minor")
    previous = state.get("price_minor")
    baseline = alert_baseline(state, amount)
    high = recent_high(state, amount)
    drop = high - amount
    target = policy.threshold_minor if policy.kind == "below_price" else None
    reached = target if target is not None and amount <= target else None
    reason = None
    if policy.kind == "new_low":
        if low is None:
            reason = "tracking_started"
        elif amount < low and baseline - amount >= policy.min_drop_minor:
            reason = "new_low"
        elif (
            previous is not None
            and amount < previous
            and drop * 100 >= high * BIG_DROP_PERCENT
            and drop >= policy.min_drop_minor
        ):
            reason = "price_drop"
    elif reached is not None and not _announced(state, reached):
        reason = "below_price"
    updated = {
        **state,
        "price_minor": amount,
        "low_minor": min(low, amount) if low is not None else amount,
        "last_alert_minor": amount if reason else baseline,
        "target_reached_minor": reached,
    }
    if low is None or amount < low:
        updated["rebounded"] = False
    if (
        reason is None
        and policy.notify_rebounds
        and low is not None
        and previous == low
        and amount > low
        and not state.get("rebounded", False)
    ):
        reason = "rebound"
        updated["rebounded"] = True
    updated["high_minor"] = amount if reason else high
    return updated, reason
