"""D1: the entry rule for a call whose reward has already been eaten.

The rule is not "skip if the first target printed" and not "skip if the price
has drifted". Both are proxies. The thing itself is what is left to earn from
the price we would actually pay:

    r = |final_target - price_we_pay| / |price_we_pay - stop|

Two of the nine fills in the ledger were priced at 0.56R and 0.40R *after* the
fill, while their published entries were 1.80R and 1.50R. The call was fine;
our entry destroyed it. This measures the trade we are about to open.

The floor is 0.4 because that is the break-even point of the measured outcome
distribution under ``trail_to_target``: a call ends at -1R (never reaches TP1),
0R (reaches TP1 and stops at breakeven), r2 (reaches TP2) or r3 (the final
target). With the channel's measured 79.4 % TP1 reach rate over twelve months
and the conditional shape of the resolved shadow calls, expected value is
0.513 * r3 - 0.206, which is zero at r3 = 0.40.

It used to be 0.9, the break-even of ``hold_to_final`` (0.322 / 0.363 = 0.89).
That policy paid nothing for a call that reached TP1 and pulled back, so it
needed almost a full 1R still on the table. The trailing policy parks the stop
on the target the call has passed, so the entry no longer has to carry the
whole reward - and 0.9 refused every single signal on 2026-12-09.
"""
from __future__ import annotations

from dataclasses import replace

import pytest

from rade.execution.engine import (
    STATE_BLOCKED,
    STATE_OPEN,
    ManagedTrade,
    build_exit_plan,
    trade_id_for,
)

from tests.test_execution import (  # noqa: F401 - fixtures live with the engine tests
    FakeBroker,
    engine_for,
    envelope,
    evaluated,
)

#: THREE_TARGETS is a SELL at 3915, stop 3925, targets 3910 / 3905 / 3900.
#: Risk is 10.00 and the reward to the final target is 15.00, so r = 1.50 at
#: the published entry.
BUY_LADDER = "XAUUSD BUY NOW 3870\nSl : 3860\nTp : 3875\nTp : 3880"


def test_the_default_floor_is_the_break_even_ratio(tmp_path):
    """0.4 is arithmetic, not taste. A different default is a different policy."""
    engine, _ledger, _broker = engine_for(tmp_path)
    assert engine.min_entry_r == pytest.approx(0.4)


def test_a_thin_entry_is_refused_before_an_order_is_sent(tmp_path):
    """At 3907 the short pays 7.00 and risks 18.00: r = 0.39, below 0.4."""
    broker = FakeBroker()
    engine, ledger, _ = engine_for(tmp_path, broker)
    broker.bid, broker.ask = 3907.0, 3907.2
    result = evaluated()

    outcome = engine.execute(result, envelope())

    assert outcome["executed"] is False
    assert outcome["state"] == STATE_BLOCKED
    assert outcome["r_at_entry"] == pytest.approx(7 / 18, abs=1e-9)
    assert broker.place_calls == [], "no order may be sent on a refused entry"

    trade = ManagedTrade.from_row(ledger.get_trade(trade_id_for(result.event_key)))
    assert trade.state == STATE_BLOCKED
    assert "reward:risk of 0.39" in trade.note
    assert "below the 0.40 floor" in trade.note


def test_an_entry_just_above_the_floor_is_taken(tmp_path):
    """At 3909 the same short pays 9.00 and risks 16.00: r = 0.56, above 0.4.

    The pair of tests is the point, and this is the entry the old floor threw
    away: at 0.9 this call was refused, and under ``trail_to_target`` it is
    worth taking because a call that reaches TP1 and pulls back now leaves at
    TP1's price instead of at breakeven.
    """
    broker = FakeBroker()
    engine, ledger, _ = engine_for(tmp_path, broker)
    broker.bid, broker.ask = 3909.0, 3909.2
    result = evaluated()

    outcome = engine.execute(result, envelope())

    assert outcome["executed"] is True
    assert len(broker.place_calls) == 1


def test_the_reward_side_is_the_final_target_not_the_first(tmp_path):
    """At 3912 the first target is 2.00 away and the last is 12.00.

    Measuring to TP1 would give r = 0.15 and refuse a call that still has two
    targets ahead of it. Under ``hold_to_final`` TP1 is not an exit, so it
    cannot be the reward side.
    """
    broker = FakeBroker()
    engine, _ledger, _ = engine_for(tmp_path, broker)
    broker.bid, broker.ask = 3912.0, 3912.2
    result = evaluated()

    outcome = engine.execute(result, envelope())

    assert outcome["executed"] is True, "the first target is not the reward side"


def test_a_buy_is_measured_from_the_ask_and_in_its_own_direction(tmp_path):
    """The buy pays the ask and earns towards a higher final target."""
    broker = FakeBroker()
    engine, _ledger, _ = engine_for(tmp_path, broker)
    # 3880 - 3875 = 5.00 of reward against 15.00 of risk: r = 0.33.
    broker.bid, broker.ask = 3874.8, 3875.0
    result = evaluated(BUY_LADDER, quote=(3870.0, 3870.0))

    outcome = engine.execute(result, envelope(BUY_LADDER))

    assert outcome["executed"] is False
    assert outcome["r_at_entry"] == pytest.approx(5 / 15, abs=1e-9)
    assert broker.place_calls == []


def test_a_buy_that_still_pays_is_taken(tmp_path):
    """At the published entry the buy has r = 1.00, so it is copied."""
    broker = FakeBroker()
    engine, _ledger, _ = engine_for(tmp_path, broker)
    broker.bid, broker.ask = 3869.8, 3870.0
    result = evaluated(BUY_LADDER, quote=(3870.0, 3870.0))

    outcome = engine.execute(result, envelope(BUY_LADDER))

    assert outcome["executed"] is True
    assert len(broker.place_calls) == 1


def test_a_market_past_the_final_target_is_left_to_the_fill_rule(tmp_path):
    """Trap three: two rules must not fire on one trade.

    When the price is already past the final target the reward is negative, and
    the entry gate must decline to judge it. The pipeline already sends that
    case to a human, and a fill that slips past the target is
    ``_fill_beyond_final_target``'s story. The gate's own answer is "no room",
    which it must report as a negative number rather than an absolute value.
    """
    plan = build_exit_plan(side="sell", entry=3915.0, stop=3925.0,
                           targets=[3910.0, 3905.0, 3900.0], size=0.03,
                           lot_step=0.01, min_lot=0.01)
    trade = ManagedTrade(
        trade_id="RADE-test", event_key="k", channel="@source", message_id=1,
        revision=0, symbol="XAUUSD", side="sell", size=0.03, entry=3915.0,
        stop=3925.0, targets=[3910.0, 3905.0, 3900.0], plan=plan,
    )
    engine, _ledger, _broker = engine_for(tmp_path)

    measured = engine._entry_reward_risk(trade, 3899.0)

    assert measured is not None
    r, remaining, risk = measured
    assert remaining == pytest.approx(-1.0), "past the target is negative, not 1.00"
    assert risk == pytest.approx(26.0)
    assert r < 0, "a market past the final target has no reward left"


def test_the_refusal_carries_the_numbers_it_was_decided_on(tmp_path):
    """A refusal has to be auditable months later without re-deriving the quote."""
    broker = FakeBroker()
    engine, ledger, _ = engine_for(tmp_path, broker)
    broker.bid, broker.ask = 3907.0, 3907.2
    result = evaluated()

    engine.execute(result, envelope())

    transitions = ledger.transitions(trade_id_for(result.event_key))
    refused = [t for t in transitions if t["status"] == "below_min_r"]
    assert len(refused) == 1, "one refusal, recorded once"
    payload = refused[0]["payload"]
    assert payload["reference"] == pytest.approx(3907.0)
    assert payload["stop"] == pytest.approx(3925.0)
    assert payload["final_target"] == pytest.approx(3900.0)
    assert payload["remaining_reward"] == pytest.approx(7.0)
    assert payload["risk_from_entry"] == pytest.approx(18.0)
    assert payload["r_at_entry"] == pytest.approx(7 / 18, abs=1e-9)
    assert payload["min_entry_r"] == pytest.approx(0.4)
    assert payload["published_entry"] == pytest.approx(3915.0), (
        "the published entry is kept beside the refusal: the gap between the "
        "two is what made the call uneconomic")


def test_the_gate_can_be_switched_off(tmp_path):
    """0 disables it, and that has to be a decision rather than a default."""
    broker = FakeBroker()
    engine, _ledger, _ = engine_for(tmp_path, broker, min_entry_r=0.0)
    broker.bid, broker.ask = 3911.0, 3911.2

    outcome = engine.execute(evaluated(), envelope())

    assert outcome["executed"] is True
    assert len(broker.place_calls) == 1


def test_a_fill_below_the_floor_is_recorded_and_still_managed(tmp_path):
    """The gate prices a quote; the fill is what we paid.

    A fill that slips below the floor is not abandoned - the position exists,
    and closing it at a loss to punish the entry is worse than managing it -
    but the number belongs in the record.
    """
    broker = FakeBroker()
    engine, ledger, _ = engine_for(tmp_path, broker)
    broker.bid, broker.ask = 3912.0, 3912.2
    result = evaluated()
    engine.execute(result, envelope())
    trade_id = trade_id_for(result.event_key)

    # The quote said 3912; the fill came back at 3907, which is 0.39R.
    broker.position_book[0] = replace(broker.position_book[0], avg_price=3907.0)
    outcome = engine.confirm_fill(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    assert outcome["filled"] is True
    trade = ManagedTrade.from_row(ledger.get_trade(trade_id))
    assert trade.state == STATE_OPEN, "a thin fill is still a trade"
    assert trade.management_stopped is False
    assert "reward:risk of 0.39" in trade.note
    statuses = [t["status"] for t in ledger.transitions(trade_id)]
    assert "below_min_r" in statuses
    flagged = [t for t in ledger.transitions(trade_id)
               if t["status"] == "below_min_r"][0]
    assert flagged["stage"] == "fill"
    assert flagged["payload"]["fill_price"] == pytest.approx(3907.0)


def test_a_fill_that_holds_the_floor_is_not_flagged(tmp_path):
    """The other side: a normal fill produces no warning, so the flag means something."""
    broker = FakeBroker()
    engine, ledger, _ = engine_for(tmp_path, broker)
    broker.bid, broker.ask = 3912.0, 3912.2
    result = evaluated()
    engine.execute(result, envelope())
    trade_id = trade_id_for(result.event_key)

    engine.confirm_fill(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    statuses = [t["status"] for t in ledger.transitions(trade_id)]
    assert "below_min_r" not in statuses
    assert "open" in statuses
