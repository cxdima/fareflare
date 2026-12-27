import pytest
from hypothesis import given
from hypothesis import strategies as st

from fareflare.domain import AlertPolicy, evaluate


def test_small_drops_accumulate_against_last_queued_alert():
    policy = AlertPolicy(min_drop_minor=5000)
    state, reason = evaluate(policy, {}, 50000)
    assert reason == "tracking_started"
    state, reason = evaluate(policy, state, 48000)
    assert reason is None
    state, reason = evaluate(policy, state, 46000)
    assert reason is None
    state, reason = evaluate(policy, state, 45000)
    assert reason == "new_low"


def test_price_rise_and_return_do_not_create_false_new_lows():
    state = {}
    reasons = []
    for amount in [50000, 40000, 50000, 40000, 35000]:
        state, reason = evaluate(AlertPolicy(), state, amount)
        reasons.append(reason)
    assert reasons == ["tracking_started", "new_low", None, "price_drop", "new_low"]


def test_threshold_crossing_rearms_after_rebound():
    policy, state = AlertPolicy(kind="below_price", threshold_minor=40000), {}
    reasons = []
    for amount in [50000, 40000, 39000, 50000, 40000]:
        state, reason = evaluate(policy, state, amount)
        reasons.append(reason)
    assert reasons == [None, "below_price", None, None, "below_price"]


def run(policy, state, amounts):
    reasons = []
    for amount in amounts:
        state, reason = evaluate(policy, state, amount)
        reasons.append(reason)
    return state, reasons


@pytest.mark.parametrize("before", [AlertPolicy(), AlertPolicy("below_price", 0, 20000)])
def test_a_target_set_above_the_price_alerts_once(before):
    state, _ = run(before, {}, [24000])
    state, reasons = run(AlertPolicy("below_price", 0, 25000), state, [24000, 23500, 21000])
    assert reasons == ["below_price", None, None]
    # Saving the same target again is no change; another one is.
    state, reasons = run(AlertPolicy("below_price", 0, 25000), state, [21000])
    assert reasons == [None]
    _, reasons = run(AlertPolicy("below_price", 0, 22000), state, [21000, 21000])
    assert reasons == ["below_price", None]


def test_a_big_drop_alerts_without_being_a_new_low():
    state, reasons = run(AlertPolicy(), {}, [19200, 26400, 26000, 20000, 20000, 19900])
    assert reasons == ["tracking_started", None, None, "price_drop", None, None]
    # The next one is measured from the highest price since, however slowly it falls.
    _, reasons = run(AlertPolicy(), state, [22000, 21500, 21000, 20460, 20400])
    assert reasons == [None, None, None, "price_drop", None]


def test_a_big_drop_respects_the_rule_a_person_chose():
    prices = [19200, 26400, 20000]
    assert run(AlertPolicy(min_drop_minor=7000), {}, prices)[1][-1] is None
    assert run(AlertPolicy("below_price", 0, 15000), {}, prices)[1] == [None] * 3


def test_state_from_an_older_release_starts_from_its_last_price():
    old = {"price_minor": 20000, "low_minor": 19200, "last_alert_minor": 19200}
    assert run(AlertPolicy(), old, [20000, 19300])[1] == [None, None]
    assert run(AlertPolicy(), old, [26400, 20000])[1] == [None, "price_drop"]


def test_a_target_announced_by_an_older_release_is_not_announced_again():
    target = AlertPolicy("below_price", 0, 25000)
    announced = {"price_minor": 24000, "low_minor": 24000, "last_alert_minor": 24000}
    _, reasons = run(target, announced, [24000, 26000, 24000])
    assert reasons == [None, None, "below_price"]
    # It never said so when the target was set above the price.
    silent = {"price_minor": 24000, "low_minor": 24000, "last_alert_minor": 30000}
    assert run(target, silent, [24000])[1] == ["below_price"]


@given(
    st.lists(st.integers(1, 1000), min_size=1, max_size=40),
    st.integers(0, 300),
    st.booleans(),
)
def test_no_slide_of_the_minimum_drop_goes_unnoticed(amounts, minimum, target_first):
    state = {}
    if target_first:
        state, _ = run(AlertPolicy("below_price", 0, 1), state, amounts[:1])
    baseline = amounts[0]
    low = amounts[0]
    for amount in amounts[1:] if target_first else amounts:
        state, reason = evaluate(AlertPolicy(min_drop_minor=minimum), state, amount)
        if reason:
            baseline = amount
        assert amount >= low or baseline - amount < max(minimum, 1)
        low = min(low, amount)


@pytest.mark.parametrize("amount", [0, -1, True, 1.5, "300"])
def test_invalid_money_is_rejected(amount):
    with pytest.raises(ValueError):
        evaluate(AlertPolicy(), {}, amount)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"kind": "bad"},
        {"min_drop_minor": -1},
        {"kind": "below_price"},
        {"kind": "below_price", "threshold_minor": 0},
    ],
)
def test_invalid_rule_is_rejected(kwargs):
    with pytest.raises(ValueError):
        AlertPolicy(**kwargs)
