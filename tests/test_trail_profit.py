"""`trail_profit` has to lock the gain, not merely stop the loss.

The operator's report, 2026-12-12:

    one trade went to 16 before crashing to 8, I had to manually close that
    trade; the second went to 22 and then reached 0. No security at all.

Both are the same fault. ``trail_to_target`` moved the stop to breakeven when
the first target printed and left it there until the second, so every point of
profit between the two targets belonged to the market, not to the position.

``trail_profit`` replaces that with a stop that ratchets a fixed distance behind
the best price the trade has seen. It never falls, so a gain that has been
locked is not given back, and it is never placed in front of the market, which
would be a fill at a price nobody could get.

The numbers 0.3R / 0.3R are measured, not chosen: see
``scripts/measure_trailing_stops.py`` and the table in ``ladder``.
"""
from __future__ import annotations

import pytest

from rade.execution import ExecutionEngine, ManagedTrade, trade_id_for
from rade.execution.ladder import (
    POLICY_TRAIL_PROFIT,
    POLICY_TRAIL_TO_TARGET,
    build_exit_plan,
)

from tests.test_execution import (  # noqa: F401 - fixtures live with the engine tests
    FIXED_LOTS,
    MAX_RISK_USD,
    FakeBroker,
    RecordingNotifier,
    engine_for,
    envelope,
    evaluated,
)

#: The fixture call: sell 3915, stop 3925, targets 3910 / 3905 / 3900.
#: Filled at 3915, so one R is ten points and 0.3R is three.
FILL = 3915.0
STOP = 3925.0
RISK = STOP - FILL


def _open_short(tmp_path, broker, **kwargs):
    """A short filled at the published entry, with three targets."""
    kwargs.setdefault("exit_policy", POLICY_TRAIL_PROFIT)
    engine, ledger, _ = engine_for(tmp_path, broker, **kwargs)
    result = evaluated()
    engine.execute(result, envelope())
    trade_id = trade_id_for(result.event_key)
    engine.confirm_fill(ManagedTrade.from_row(ledger.get_trade(trade_id)))
    return engine, ledger, trade_id


def _trade(ledger, trade_id):
    return ManagedTrade.from_row(ledger.get_trade(trade_id))


def _quote(broker, price):
    """Put the market at ``price``. For a short the ask is what closes it."""
    broker.ask = price
    broker.bid = price - 0.2


# ---------------------------------------------------------------------------
# the plan
# ---------------------------------------------------------------------------

def test_the_shipped_default_is_trail_profit():
    """The default is the shipped behaviour, not a leftover."""
    plan = build_exit_plan(side="sell", entry=FILL, stop=STOP,
                           targets=[3910, 3905, 3900], size=0.02,
                           lot_step=0.01, min_lot=0.01)
    assert plan.policy == POLICY_TRAIL_PROFIT


def test_the_engine_defaults_to_the_trailing_policy(tmp_path):
    engine, _ledger, _broker = engine_for(tmp_path, exit_policy=None)
    assert engine.exit_policy == POLICY_TRAIL_PROFIT


def test_the_plan_has_one_leg_and_it_is_the_final_target():
    """The stop is moved by the manager, so there is no ladder to build.

    One leg also means nothing can be blocked by the broker's lot step: the
    whole position is still closed by the broker's attached take profit.
    """
    plan = build_exit_plan(side="sell", entry=FILL, stop=STOP,
                           targets=[3910, 3905, 3900], size=0.02,
                           lot_step=0.01, min_lot=0.01)
    assert [leg.label for leg in plan.legs] == ["final"]
    assert plan.legs[0].action == "broker_target"
    assert plan.legs[0].quantity == pytest.approx(0.02)
    assert plan.legs[0].stop_after_kind == "none"
    assert plan.final_target == pytest.approx(3900.0)


# ---------------------------------------------------------------------------
# the ratchet
# ---------------------------------------------------------------------------

def test_nothing_moves_before_the_trade_earns_the_engagement_distance(tmp_path):
    """Below 0.3R the stop it was given applies: there is nothing to protect."""
    broker = FakeBroker()
    engine, ledger, trade_id = _open_short(tmp_path, broker)

    # 0.2R in profit - 3913, two points from the fill.
    _quote(broker, 3913.0)
    outcome = engine.manage_trade(_trade(ledger, trade_id))

    assert broker.modify_calls == [], "no stop move below the engagement distance"
    assert outcome.get("waiting") is True
    assert _trade(ledger, trade_id).current_stop == pytest.approx(STOP)


def test_the_stop_ratchets_behind_the_best_price(tmp_path):
    """At 0.5R in profit the stop is 0.3R behind the best, so 0.2R is locked."""
    broker = FakeBroker()
    engine, ledger, trade_id = _open_short(tmp_path, broker)

    _quote(broker, 3910.0)          # 5 points = 0.5R
    outcome = engine.manage_trade(_trade(ledger, trade_id))

    assert outcome.get("trail") is True
    # best 3910, stop 3910 + 3 = 3913, which is 2 points above the fill.
    assert outcome["stop"] == pytest.approx(3913.0)
    assert outcome["locked_r"] == pytest.approx(0.2)
    assert broker.modify_calls[-1]["stop_loss"] == pytest.approx(3913.0)
    assert _trade(ledger, trade_id).current_stop == pytest.approx(3913.0)


def test_a_pullback_never_loosens_the_stop(tmp_path):
    """The stop follows the best price, not the current one.

    A stop that follows the market falls with it. This is the difference
    between protecting a gain and chasing a loss.
    """
    broker = FakeBroker()
    engine, ledger, trade_id = _open_short(tmp_path, broker)

    _quote(broker, 3908.0)          # 0.7R
    engine.manage_trade(_trade(ledger, trade_id))
    locked = _trade(ledger, trade_id).current_stop
    assert locked == pytest.approx(3911.0)

    # The market gives back most of the move but does not reach the stop.
    _quote(broker, 3912.0)
    before = len(broker.modify_calls)
    engine.manage_trade(_trade(ledger, trade_id))

    assert len(broker.modify_calls) == before, "no move on a pullback"
    assert _trade(ledger, trade_id).current_stop == pytest.approx(locked)


def test_the_stop_is_never_placed_in_front_of_the_market(tmp_path):
    """A stop at or beyond the price is a fill nobody could get.

    With a one-tick trail the level lands on the market itself. The engine
    must refuse the move rather than send a level the broker will reject, and
    the position stays protected by the stop it already carries.
    """
    broker = FakeBroker()
    engine, ledger, trade_id = _open_short(tmp_path, broker,
                                           trail_distance_r=0.0)

    _quote(broker, 3908.0)
    outcome = engine.manage_trade(_trade(ledger, trade_id))

    assert outcome.get("trail") is not True
    assert broker.modify_calls == []
    assert _trade(ledger, trade_id).current_stop == pytest.approx(STOP)


def test_the_high_water_mark_survives_a_restart(tmp_path):
    """A restart must not forget the best price and quietly loosen the stop."""
    broker = FakeBroker()
    engine, ledger, trade_id = _open_short(tmp_path, broker)

    _quote(broker, 3908.0)
    engine.manage_trade(_trade(ledger, trade_id))
    assert _trade(ledger, trade_id).best_price == pytest.approx(3908.0)

    restarted = ExecutionEngine(broker=broker, ledger=ledger,
                                notifier=RecordingNotifier(),
                                log=lambda line: None,
                                fixed_lots=FIXED_LOTS,
                                max_trade_risk_usd=MAX_RISK_USD,
                                exit_policy=POLICY_TRAIL_PROFIT)
    # The market has retraced, so the current price is worse than the high.
    _quote(broker, 3912.0)
    before = len(broker.modify_calls)
    restarted.manage_trade(_trade(ledger, trade_id))

    assert len(broker.modify_calls) == before
    trade = _trade(ledger, trade_id)
    assert trade.best_price == pytest.approx(3908.0), "the high was remembered"
    assert trade.current_stop == pytest.approx(3911.0), "and so was the stop"


def test_a_refused_modification_does_not_stop_management(tmp_path):
    """A trailing stop is refused routinely while the price moves fast.

    That is not a fault: the stop that is attached still protects the position,
    and the next pass tries again. Escalating it to a human would stop managing
    a live trade for a transient refusal.
    """
    broker = FakeBroker()
    engine, ledger, trade_id = _open_short(tmp_path, broker)
    broker.mislead_modify = True          # reports failure, applies the level

    _quote(broker, 3908.0)
    outcome = engine.manage_trade(_trade(ledger, trade_id))

    trade = _trade(ledger, trade_id)
    assert trade.management_stopped is False
    assert trade.current_stop == pytest.approx(3911.0), "read back from the broker"
    assert outcome.get("trail") is True


def test_the_trail_carries_the_final_target(tmp_path):
    """A stop-only modification drops the take profit at this broker.

    The 2026-12-02 trade RADE-e2f2e9a3 stopped automatic management because of
    exactly that, so every stop move here sends both levels.
    """
    broker = FakeBroker()
    engine, ledger, trade_id = _open_short(tmp_path, broker)

    _quote(broker, 3908.0)
    engine.manage_trade(_trade(ledger, trade_id))

    assert broker.modify_calls[-1]["take_profit"] == pytest.approx(3900.0)


def test_the_trail_works_for_a_long(tmp_path):
    """The mirror image: the stop follows the bid up and never comes back."""
    broker = FakeBroker(bid=3900.0, ask=3900.2)
    text = "XAUUSD BUY NOW 3900\nSl : 3890\nTp : 3910\nTp : 3915\nTp : 3920"
    engine, ledger, _ = engine_for(tmp_path, broker,
                                   exit_policy=POLICY_TRAIL_PROFIT)
    result = evaluated(text)
    engine.execute(result, envelope(text))
    trade_id = trade_id_for(result.event_key)
    engine.confirm_fill(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    # A buy fills at the ask, so the risk is measured from that, not from the
    # published 3900.
    fill = _trade(ledger, trade_id).fill_price
    risk = abs(fill - 3890.0)
    expected = 3908.0 - 0.3 * risk

    broker.bid, broker.ask = 3908.0, 3908.2      # 0.8R up
    engine.manage_trade(_trade(ledger, trade_id))
    assert _trade(ledger, trade_id).current_stop == pytest.approx(expected)

    broker.bid, broker.ask = expected + 0.2, expected + 0.4   # above the stop
    engine.manage_trade(_trade(ledger, trade_id))
    assert _trade(ledger, trade_id).current_stop == pytest.approx(expected)


def test_the_trail_does_not_run_under_the_old_policy(tmp_path):
    """A retained policy must keep behaving exactly as it did."""
    broker = FakeBroker()
    engine, ledger, trade_id = _open_short(tmp_path, broker,
                                           exit_policy=POLICY_TRAIL_TO_TARGET)

    _quote(broker, 3908.0)
    engine.manage_trade(_trade(ledger, trade_id))

    trade = _trade(ledger, trade_id)
    # trail_to_target moves the stop to breakeven at TP1 and no further.
    assert trade.current_stop == pytest.approx(FILL)


def test_the_notification_fires_once_per_half_r(tmp_path):
    """A stop can move a dozen times inside one R.

    Narrating each move would train the operator to stop reading the alerts,
    which is the failure mode every other notification here is written to
    avoid.
    """
    notifier = RecordingNotifier()
    broker = FakeBroker()
    engine, ledger, trade_id = _open_short(tmp_path, broker, notifier=notifier)

    for price in (3908.0, 3907.0, 3906.0):
        _quote(broker, price)
        engine.manage_trade(_trade(ledger, trade_id))

    trails = [text for text in notifier.sent if "STOP TRAILED" in text]
    assert len(trails) == 1, notifier.sent
