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

def _touch_tp2(broker):
    """The market reaches the second target, from above, without gapping.

    TP2 is 3905 and the fill is 3915, so breakeven sits 10 points behind the
    market: a valid stop with room to spare. That is the whole reason the move
    lives here rather than at the first target.
    """
    broker.bid, broker.ask = 3904.5, 3904.7

def test_tp1_is_held_through_in_full(tmp_path):
    """The first target moves nothing.

    Holding in full through TP1 is the policy. Moving the stop there either
    arms it on the target - which exits at it - or, when the fill is past the
    target, cannot be armed at all. Neither is a hold, so nothing happens.
    """
    broker = FakeBroker()
    engine, ledger, trade_id = _open_short(tmp_path, broker)
    _touch_tp1(broker)

    engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    assert not broker.modify_calls, "TP1 moved the stop; the policy holds in full"
    after = ManagedTrade.from_row(ledger.get_trade(trade_id))
    assert after.state != "closed"
    assert after.current_stop == pytest.approx(3925.0)
    assert after.legs_done == 0, "TP1 is not a step of the ladder any more"

def test_the_stop_goes_to_our_fill_not_to_the_target(tmp_path):
    """The whole point: a stop at the target is an exit, not a hold.

    With the stop at 3905 - the second target - the position closes on the
    next uptick and the final target is decoration. With it at 3915 the trade
    has 10 points of room to retrace and still runs to 3900.
    """
    broker = FakeBroker()
    engine, ledger, trade_id = _open_short(tmp_path, broker)
    _touch_tp2(broker)

    engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    assert broker.modify_calls, "TP2 did not move the stop at all"
    armed = broker.modify_calls[-1]["stop_loss"]
    assert armed == pytest.approx(3915.0), (
        "the stop went to breakeven, which is where this trade stops being a loss")
    assert armed != pytest.approx(3905.0), (
        "the stop was armed on a target, which exits there by construction")

def test_the_trade_is_still_open_and_still_targeted_after_the_stop_moves(tmp_path):
    """Moving the stop must not close anything, and must keep the final target."""
    broker = FakeBroker()
    engine, ledger, trade_id = _open_short(tmp_path, broker)
    _touch_tp2(broker)

    engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    after = ManagedTrade.from_row(ledger.get_trade(trade_id))
    assert after.state not in ("closed",), "TP2 closed the position instead of holding"
    assert after.legs_done == 1, "the ladder did not record the stop move as done"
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
    _touch_tp2(broker)

    broker.mislead_modify = True          # applies the change, reports failure
    outcome = engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    assert broker.modify_calls, "the move was attempted"
    stages = [(t.get("stage"), t.get("status")) for t in ledger.transitions(trade_id)]
    assert ("tp2", "stop_moved_to_breakeven") in stages, (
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
    _touch_tp2(broker)

    broker.fail_modify = True             # raises, changes nothing
    outcome = engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    stages = [(t.get("stage"), t.get("status")) for t in ledger.transitions(trade_id)]
    assert ("tp2", "stop_deferred") in stages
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


# ---------------------------------------------------------------------------
# 2026-12-07: the geometry the suite never built - a fill BETTER than TP1
# ---------------------------------------------------------------------------
#
# Every test above fills at the published entry, so the market is always on the
# safe side of breakeven by the time the first target prints. The live trade did
# not: it filled 3784.83 with TP1 at 3786, half a point past the target, because
# the channel posts after the move has started. Breakeven was behind the market
# from the first tick, the move was refused, and the operator read the refusal
# as a failure and closed the position by hand.
#
# The numbers below are that geometry, scaled onto the fixture's call.

PAST_TP1 = ("XAUUSD SELL NOW 3915\nSl : 3925\n"
            "Tp : 3910\nTp : 3905\nTp : 3895")


def _open_short_filled_past_tp1(tmp_path, broker):
    """A short filled better than its first target.

    Published 3915, stop 3925, targets 3910 / 3905 / 3895. The fill is 3909.5,
    past TP1 3910, so a stop at breakeven sits behind the market. r =
    14.5 / 15.5 = 0.94, so the entry floor accepts the trade.
    """
    engine, ledger, _ = engine_for(tmp_path, broker)
    result = evaluated(PAST_TP1, quote=(3909.5, 3909.7))
    engine.execute(result, envelope())
    trade_id = trade_id_for(result.event_key)
    trade = ManagedTrade.from_row(ledger.get_trade(trade_id))
    engine.confirm_fill(trade)
    return engine, ledger, trade_id


def test_a_fill_past_tp1_does_not_produce_a_refusal(tmp_path):
    """TP1 must not attempt a move that cannot succeed.

    With the fill past TP1, breakeven is behind the market by construction, so
    the attempt can only fail. It wrote "the tp1 stop could not be moved to
    breakeven" into the ledger and sent "[STOP NOT MOVED]" to the operator,
    who read it as a failure and closed a position that was still inside its
    designed risk.
    """
    broker = FakeBroker(bid=3909.5, ask=3909.7)
    engine, ledger, trade_id = _open_short_filled_past_tp1(tmp_path, broker)

    engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    stages = [(t.get("stage"), t.get("status")) for t in ledger.transitions(trade_id)]
    assert not any(status == "stop_move_refused" for _, status in stages), (
        "TP1 produced a refusal: with the fill past the target a breakeven stop "
        "is behind the market, so the attempt cannot do anything but fail")
    assert not broker.modify_calls, (
        "TP1 moved the stop; the policy holds in full through the first target")
    after = ManagedTrade.from_row(ledger.get_trade(trade_id))
    assert after.state != "closed", "TP1 closed the position instead of holding"
    assert after.current_stop == pytest.approx(3925.0), (
        "the stop left its original level at TP1")


def test_the_stop_moves_to_our_fill_when_tp2_prints(tmp_path):
    """The stop move belongs at the second target, where there is room.

    At TP2 the market is 4.5 points beyond the fill, so breakeven is a valid
    stop and arms with no clamp, no wait and no refusal.
    """
    broker = FakeBroker(bid=3909.5, ask=3909.7)
    engine, ledger, trade_id = _open_short_filled_past_tp1(tmp_path, broker)

    # TP1 is already passed at the fill. Nothing may happen here.
    engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))
    assert not broker.modify_calls, (
        "the stop moved at TP1, so this test cannot tell TP1 from TP2")

    broker.bid, broker.ask = 3904.5, 3904.7      # TP2 3905 passed
    engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    assert broker.modify_calls, "TP2 did not move the stop"
    assert broker.modify_calls[-1]["stop_loss"] == pytest.approx(3909.5), (
        "the stop went somewhere other than our own fill")
    stages = [(t.get("stage"), t.get("status")) for t in ledger.transitions(trade_id)]
    assert ("tp2", "stop_moved_to_breakeven") in stages, (
        "the move was recorded against the wrong target; the stop move belongs "
        "to the second target, not the first")
    after = ManagedTrade.from_row(ledger.get_trade(trade_id))
    assert after.current_stop == pytest.approx(3909.5)
    assert after.legs_done == 1, "the stop-move step was not recorded as done"
    assert after.state != "closed", "moving the stop closed the position"


def test_a_two_target_call_gets_no_stop_move_leg():
    """With two targets there is nothing to pass, so nothing moves.

    The stop move exists to make the *last* leg reachable without carrying the
    full 1R through it. With only two targets, holding through the first is the
    whole policy and the broker's target closes it.
    """
    from rade.execution.ladder import ACTION_BROKER_TARGET, build_exit_plan

    plan = build_exit_plan(side="sell", entry=3915, stop=3925,
                           targets=[3910, 3900], size=0.02,
                           lot_step=0.01, min_lot=0.01)

    assert len(plan.legs) == 1, (
        f"a two-target call built {len(plan.legs)} legs; only the broker target "
        "belongs there")
    assert plan.legs[0].action == ACTION_BROKER_TARGET
