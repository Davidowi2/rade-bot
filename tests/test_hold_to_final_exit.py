"""`hold_to_final` has to actually hold through the first target.

The first live trade of the week, 2026-12-06:

    message 19739, published 23:18:25, received 23:18:26.7
    sell 0.02, published entry 3811, stop 3820, targets 3800 / 3795 / 3790
    filled at 3804.4                      -> r = 0.92, just over the 0.9 floor
    TP1 3800 touched 23:24:21             -> stop moved to 3800
    closed 23:24:29 at 3800.01            -> +$8.78, final target was 3790
                                            and would have paid +$28.80

Two faults produced that, and both are tested here.

The ladder moved the stop **to** the first target. At the instant the target is
touched, a stop sitting on it is at the market, so the first tick back closes
the position - the policy said "hold in full" and the code exited at TP1. It
moves to breakeven now.

The broker also answered the modification with a refusal and then filled a stop
at 3800.01, so the move had landed while the ledger kept 3820 - a stop that
cannot close a short at 3800.01. The refusal path now asks the broker what it
carries instead of believing the boolean.
"""
from __future__ import annotations

import pytest

from rade.execution.engine import ManagedTrade, trade_id_for

from tests.test_execution import (  # noqa: F401 - fixtures live with the engine tests
    FakeBroker,
    engine_for,
    envelope,
    evaluated,
)

def _open_short(tmp_path, broker):
    """A short filled at the published entry, with three targets.

    Published 3915 / stop 3925 / targets 3910, 3905, 3900. The fill is 3915, so
    r = 15 / 10 = 1.5 and the entry floor lets it through.
    """
    engine, ledger, _ = engine_for(tmp_path, broker)
    result = evaluated()
    engine.execute(result, envelope())
    trade_id = trade_id_for(result.event_key)
    trade = ManagedTrade.from_row(ledger.get_trade(trade_id))
    engine.confirm_fill(trade)
    return engine, ledger, trade_id

def _touch_tp1(broker):
    """The market reaches the first target, from above, without gapping.

    A short's target is reached when the *ask* is at or below it - the price a
    buy-back would actually pay. The ask sits 0.3 past the target, so a stop on
    the target would be 0.3 from the market: accepted, and gone on the next
    uptick.
    """
    broker.bid, broker.ask = 3909.5, 3909.7

def test_the_tp1_stop_goes_to_our_fill_not_to_the_target(tmp_path):
    """The whole point: a stop at the target is an exit, not a hold.

    With the stop at 3910 the position closes on the next uptick and the final
    target is decoration. With it at 3915 the trade has 5 points of room to
    retrace and still runs to 3900.
    """
    broker = FakeBroker()
    engine, ledger, trade_id = _open_short(tmp_path, broker)
    _touch_tp1(broker)

    engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    assert broker.modify_calls, "TP1 did not move the stop at all"
    armed = broker.modify_calls[-1]["stop_loss"]
    assert armed == pytest.approx(3915.0), (
        "the stop went to breakeven, which is where this trade stops being a loss")
    assert armed != pytest.approx(3910.0), (
        "the stop was armed on the first target, which exits there by construction")

def test_the_trade_is_still_open_and_still_targeted_after_tp1(tmp_path):
    """Moving the stop must not close anything, and must keep the final target."""
    broker = FakeBroker()
    engine, ledger, trade_id = _open_short(tmp_path, broker)
    _touch_tp1(broker)

    engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    after = ManagedTrade.from_row(ledger.get_trade(trade_id))
    assert after.state not in ("closed",), "TP1 closed the position instead of holding"
    assert after.legs_done == 1, "the ladder did not record TP1 as done"
    assert after.current_stop == pytest.approx(3915.0)
    # The broker's own take profit is what closes it, at the last target.
    targets = [order.price for order in broker.open_book if order.type == "limit"]
    assert 3900.0 in [pytest.approx(t) for t in targets], (
        "the final target was dropped when the stop moved")

def test_a_refused_stop_move_that_the_broker_applied_is_recorded(tmp_path):
    """The broker's levels decide, not the call's boolean.

    This is the live failure exactly: the SDK said the move to the target was
    refused, and the position was then closed on that very level. Believing the
    boolean left the ledger claiming a stop it could not have had.
    """
    broker = FakeBroker()
    engine, ledger, trade_id = _open_short(tmp_path, broker)
    _touch_tp1(broker)

    broker.mislead_modify = True          # applies the change, reports failure
    outcome = engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    assert broker.modify_calls, "the move was attempted"
    stages = [(t.get("stage"), t.get("status")) for t in ledger.transitions(trade_id)]
    assert ("tp1", "stop_moved_to_breakeven") in stages, (
        "the move landed and was not recorded; the ledger now disagrees with "
        "the account about where the risk is")
    assert not any(status == "stop_deferred" for _, status in stages), (
        "a refusal that was really applied was deferred, so the retry would "
        "fight the broker")
    after = ManagedTrade.from_row(ledger.get_trade(trade_id))
    assert after.current_stop == pytest.approx(3915.0)
    assert outcome.get("retry") is not True

def test_a_genuine_refusal_is_still_deferred(tmp_path):
    """The re-read must not turn every refusal into a success.

    A broker that refuses and does *not* move the level is the ordinary case,
    and it still has to wait for the next pass rather than being recorded as
    done.
    """
    broker = FakeBroker()
    engine, ledger, trade_id = _open_short(tmp_path, broker)
    _touch_tp1(broker)

    broker.fail_modify = True             # raises, changes nothing
    outcome = engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    stages = [(t.get("stage"), t.get("status")) for t in ledger.transitions(trade_id)]
    assert ("tp1", "stop_deferred") in stages
    assert not any(status == "stop_updated" for _, status in stages)
    after = ManagedTrade.from_row(ledger.get_trade(trade_id))
    assert after.current_stop == pytest.approx(3925.0), (
        "the stop was moved in the ledger by a call that raised")
    assert outcome.get("retry") is True

def test_a_refusal_on_a_non_breakeven_move_is_also_read_back(tmp_path):
    """The same fault in the path `hold_to_final` no longer uses.

    The three-target ladder still moves its stop to TP1, which is not breakeven,
    so it does not go through the repair path. A refusal there must be read back
    the same way - otherwise the fix only covers the policy that happens to be
    configured today, and the next one inherits the bug.
    """
    from rade.execution.ladder import ExitLeg

    broker = FakeBroker()
    engine, ledger, trade_id = _open_short(tmp_path, broker)
    trade = ManagedTrade.from_row(ledger.get_trade(trade_id))

    # A level above the market and below the fill: a valid, risk-reducing move
    # that is not breakeven.
    broker.bid, broker.ask = 3909.8, 3910.0
    leg = ExitLeg(label="tp2", target=3910.0, fraction=0.0, quantity=0.0,
                  managed=False, action="stop_move",
                  stop_after_kind="target", stop_after_value=3912.0,
                  expected_remaining_after=0.02)
    broker.mislead_modify = True          # applies the change, reports failure

    engine._apply_stop(trade, leg, broker.position_book[0], broker.quote())

    stages = [(t.get("stage"), t.get("status")) for t in ledger.transitions(trade_id)]
    assert ("tp2", "stop_updated") in stages, (
        "a refused move that the broker applied was deferred on the general path")
    after = ManagedTrade.from_row(ledger.get_trade(trade_id))
    assert after.current_stop == pytest.approx(3912.0)
