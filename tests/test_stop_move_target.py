"""A stop move must never cost the position its take profit.

Two live trades on 2026-12-02 showed the failure in both of its shapes:

``RADE-e2f2e9a3`` passed TP1, the stop moved, and the position was then left
with a stop and **no target**. The repair path asked the broker for the target
on its own, the broker refused, and the engine sent "Automatic management
stopped for trade ... the final take profit could not be re-attached".

``RADE-22773cde`` passed TP1, the stop moved to the TP1 level, the position
closed on that stop, and the ledger recorded it as *"closed before any ladder
step ran"* with ``current_stop`` still at the original level - because the
verification read found the position gone and the move was deferred instead of
recorded.

The engine tests did not catch the first one because ``FakeBroker`` keeps the
target when a modification omits it. The real broker replaces the protective
pair. ``PairReplacingBroker`` below is that broker, so the invariant is tested
against the behaviour that actually broke.
"""
from __future__ import annotations

import pytest

from rade.execution.engine import (
    STATE_CLOSED,
    STATE_OPEN,
    STATE_REVIEW,
    ManagedTrade,
    trade_id_for,
)
from rade.execution.guards import RiskLimits
from tests.test_execution import (
    FIXED_LOTS,
    FakeBroker,
    engine_for,
    envelope,
    evaluated,
)

#: The final target of ``THREE_TARGETS``. TP1 is 3910, and the stop moves to
#: *breakeven* when it is passed - the fill is 3915 - because a stop on the
#: target is at the market and exits there. See ``ladder._hold_to_final_plan``.
FINAL_TARGET = 3900.0
TP1 = 3910.0
BREAKEVEN = 3915.0


class PairReplacingBroker(FakeBroker):
    """A broker that replaces a position's protective pair on modification.

    This is the behaviour the live broker showed: an edit naming only the stop
    leaves the position without a target, and a follow-up naming only the
    target is refused. ``FakeBroker`` patches each level independently, which
    is why the engine's stop-only edit looked safe in the suite.
    """

    def modify_position(self, *, position_id, stop_loss=None, take_profit=None):
        if stop_loss is not None and take_profit is None:
            # The pair is replaced, not patched: the target order is gone, so
            # the position no longer resolves to a target at all.
            position = self._position(position_id)
            if position is not None and position.take_profit_id is not None:
                self.open_book = [order for order in self.open_book
                                  if order.id != position.take_profit_id]
        if take_profit is not None and stop_loss is None:
            # Refused, as the live broker refused it.
            self.modify_calls.append({"position_id": position_id,
                                      "stop_loss": stop_loss,
                                      "take_profit": take_profit})
            return False
        return super().modify_position(position_id=position_id,
                                       stop_loss=stop_loss,
                                       take_profit=take_profit)


class StopClosingBroker(FakeBroker):
    """A broker whose stop, once armed at the market, takes the position out.

    ``RADE-22773cde``: the stop moved to the TP1 level and filled there before
    the engine could read the move back.
    """

    close_on_stop = True

    def modify_position(self, *, position_id, stop_loss=None, take_profit=None):
        ok = super().modify_position(position_id=position_id,
                                     stop_loss=stop_loss,
                                     take_profit=take_profit)
        if ok and stop_loss is not None and self.close_on_stop:
            self.position_book = [position for position in self.position_book
                                  if position.id != position_id]
        return ok


def _open_a_trade(tmp_path, broker):
    engine, ledger, _ = engine_for(tmp_path, broker)
    result = evaluated()
    engine.execute(result, envelope())
    trade_id = trade_id_for(result.event_key)
    engine.confirm_fill(ManagedTrade.from_row(ledger.get_trade(trade_id)))
    return engine, ledger, trade_id


def _reach_tp2(broker) -> None:
    """Price reaches TP2 (3905) for a short: the ask falls to it.

    The stop move lives at the second target. At the first it cannot arm: the
    fill is 3915, so when TP1 3910 prints the market is still above breakeven.
    """
    broker.bid, broker.ask = 3904.5, 3904.7


def test_the_stop_move_carries_the_final_target(tmp_path):
    """One call, both levels. A stop-only edit is what dropped the target."""
    broker = PairReplacingBroker()
    engine, ledger, trade_id = _open_a_trade(tmp_path, broker)
    _reach_tp2(broker)

    outcome = engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    assert outcome["stop_moved"] is True
    move = broker.modify_calls[0]
    assert move["stop_loss"] == pytest.approx(BREAKEVEN)
    assert move["take_profit"] == pytest.approx(FINAL_TARGET), (
        "the stop move must carry the target; on its own it drops it")


def test_the_position_keeps_its_target_and_stays_managed(tmp_path):
    """The 2026-12-02 review message must not be reachable from a stop move."""
    broker = PairReplacingBroker()
    engine, ledger, trade_id = _open_a_trade(tmp_path, broker)
    notifier = engine.notifier
    _reach_tp2(broker)

    outcome = engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    assert outcome.get("stopped") is not True
    trade = ManagedTrade.from_row(ledger.get_trade(trade_id))
    assert trade.state == STATE_OPEN, (
        f"the trade went to {trade.state!r}; a stop move must not stop management")
    assert trade.management_stopped is False

    position = broker.position_book[0]
    assert position.take_profit_id is not None, "the position lost its target"
    levels = engine._attached_levels(position)
    assert levels.take_profit == pytest.approx(FINAL_TARGET)

    assert not any("Automatic management stopped" in text for text in notifier.sent), (
        "no review alert may be sent for a routine stop move")


def test_a_stop_move_that_closes_the_position_is_recorded_as_the_cause(tmp_path):
    """The ledger must not claim no ladder step ran when one closed the trade."""
    broker = StopClosingBroker()
    engine, ledger, trade_id = _open_a_trade(tmp_path, broker)
    _reach_tp2(broker)

    engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    trade = ManagedTrade.from_row(ledger.get_trade(trade_id))
    assert trade.state == STATE_CLOSED
    assert trade.current_stop == pytest.approx(BREAKEVEN), (
        "the stop that closed the trade must be the stop the ledger records")
    assert "closed on it" in trade.note, (
        f"the note must name the stop move as the cause, not 'before any ladder "
        f"step ran': {trade.note!r}")
    assert trade.state != STATE_REVIEW


def test_a_stop_move_that_cannot_be_read_back_is_still_deferred(tmp_path):
    """A read that fails while the position is alive is a retry, not a close."""
    broker = PairReplacingBroker()
    engine, ledger, trade_id = _open_a_trade(tmp_path, broker)
    _reach_tp2(broker)

    # The position is still open, but the stop never appears where it was put.
    original = broker.modify_position

    def modify_without_effect(*, position_id, stop_loss=None, take_profit=None):
        broker.modify_calls.append({"position_id": position_id,
                                    "stop_loss": stop_loss,
                                    "take_profit": take_profit})
        return True

    broker.modify_position = modify_without_effect
    try:
        outcome = engine.manage_trade(
            ManagedTrade.from_row(ledger.get_trade(trade_id)))
    finally:
        broker.modify_position = original

    assert outcome.get("retry") is True
    trade = ManagedTrade.from_row(ledger.get_trade(trade_id))
    assert trade.state == STATE_OPEN
    assert trade.current_stop != pytest.approx(TP1), (
        "an unconfirmed move must not be written as if it happened")


def test_the_breakeven_repair_also_carries_the_target(tmp_path):
    """The other stop-moving call site had the same shape of defect."""
    broker = PairReplacingBroker(bid=3915.0, ask=3915.2)
    # The fill is deliberately past TP1, which the entry floor now refuses
    # outright. This test is about the repair call carrying the target with it,
    # so the floor is switched off rather than the scenario changed.
    engine, ledger, _ = engine_for(tmp_path, broker, min_entry_r=0.0)
    # The fill moves several price units; this test is about the stop move, not
    # about slippage, so it sets its own limit.
    engine.limits = RiskLimits(max_slippage=10.0)
    # The fill lands past TP1, which the entry floor refuses outright; the floor
    # is switched off above so the repair call site can be reached at all.
    text = "XAUUSD SELL NOW 3915\nSl : 3925\nTp : 3912\nTp : 3905\nTp : 3900"
    result = evaluated(text)

    broker.bid, broker.ask = 3911.4, 3911.6
    engine.execute(result, envelope(text))
    trade_id = trade_id_for(result.event_key)
    engine.confirm_fill(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    # The stop move lives at TP2 (3905), where the market is below our fill and
    # breakeven is armable.
    broker.bid, broker.ask = 3904.8, 3905.0
    engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    assert broker.modify_calls, "the repair path did not run"
    move = broker.modify_calls[0]
    assert move["stop_loss"] == pytest.approx(3911.4), "breakeven, not the loss level"
    assert move["take_profit"] == pytest.approx(3900.0)
    assert broker.position_book[0].take_profit_id is not None


# ---------------------------------------------------------------------------
# A review trade whose position is gone must not hold the only slot for ever
# ---------------------------------------------------------------------------

def _park_in_review(ledger, trade_id):
    row = ledger.get_trade(trade_id)
    row["state"] = STATE_REVIEW
    row["management_stopped"] = True
    ledger.update_trade(row)


def test_a_review_trade_whose_position_is_gone_is_closed(tmp_path):
    """2026-12-02: the position closed, the row stayed review, trading stopped."""
    broker = FakeBroker()
    engine, ledger, trade_id = _open_a_trade(tmp_path, broker)
    _park_in_review(ledger, trade_id)
    broker.position_book.clear()          # the broker no longer holds it

    summary = engine.manage()

    assert summary["review_resolved"] == 1
    trade = ManagedTrade.from_row(ledger.get_trade(trade_id))
    assert trade.state == STATE_CLOSED
    assert "waiting for review" in trade.note


def test_a_review_trade_with_a_live_position_is_left_for_the_human(tmp_path):
    """Resolving a gone position must not become managing a live one."""
    broker = FakeBroker()
    engine, ledger, trade_id = _open_a_trade(tmp_path, broker)
    _park_in_review(ledger, trade_id)

    summary = engine.manage()

    assert summary["review_resolved"] == 0
    assert ManagedTrade.from_row(ledger.get_trade(trade_id)).state == STATE_REVIEW
    assert broker.modify_calls == [], "a review trade must not be managed"


def test_an_unreadable_position_feed_does_not_close_a_review_trade(tmp_path):
    """A failed read is not evidence the position is gone."""
    broker = FakeBroker()
    engine, ledger, trade_id = _open_a_trade(tmp_path, broker)
    _park_in_review(ledger, trade_id)
    broker.fail_positions = True

    summary = engine.manage()

    assert summary["review_resolved"] == 0
    assert ManagedTrade.from_row(ledger.get_trade(trade_id)).state == STATE_REVIEW


def test_the_slot_is_free_again_after_a_review_trade_is_resolved(tmp_path):
    """The point of the fix: the next signal is not refused for a ghost."""
    broker = FakeBroker()
    engine, ledger, trade_id = _open_a_trade(tmp_path, broker)
    _park_in_review(ledger, trade_id)
    broker.position_book.clear()
    engine.manage()

    later = evaluated("XAUUSD SELL NOW 3915\nSl : 3925\nTp : 3908\nTp : 3900", mid=777)
    outcome = engine.execute(later, envelope(
        "XAUUSD SELL NOW 3915\nSl : 3925\nTp : 3908\nTp : 3900", mid=777))

    assert outcome.get("executed") is True, (
        f"the next signal was still refused: {outcome.get('reason')!r}")


def test_a_review_trade_that_never_filled_is_left_for_the_human(tmp_path):
    """No position id means an order may still be live; nothing to conclude."""
    broker = FakeBroker()
    broker.withhold_fill = True
    engine, ledger, _ = engine_for(tmp_path, broker, fill_timeout_s=0.0)
    result = evaluated()
    engine.execute(result, envelope())
    trade_id = trade_id_for(result.event_key)
    engine.manage()
    assert ManagedTrade.from_row(ledger.get_trade(trade_id)).state == STATE_REVIEW

    summary = engine.manage()

    assert summary["review_resolved"] == 0
    assert ManagedTrade.from_row(ledger.get_trade(trade_id)).state == STATE_REVIEW
