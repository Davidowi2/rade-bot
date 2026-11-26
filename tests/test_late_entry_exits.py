"""The late-entry fixes: a stop that would close the trade at a loss.

The channel posts a call after the move has started, so the copier arrives
after the trader's first target has printed. Two things used to go wrong then,
and both cost real money on the demo account:

* the "move the stop to TP1" rule armed a stop that was already behind our
  fill, so the position was closed out at a loss within minutes while the
  trader sat on the same call in profit;
* when the final target was reached, the manager sent its own market close
  while the broker's attached take profit was still live, so two exits raced
  for one position and the loser of that race paid the spread.

The first live loss was the second of these: a trade closed at 3777.99 by
"the attached stop", which was exactly the trader's TP1.
"""
from __future__ import annotations

import pytest

from rade.execution.engine import ManagedTrade, trade_id_for

from tests.test_execution import (  # noqa: F401 - fixtures live with the engine tests
    FIXED_LOTS,
    FakeBroker,
    engine_for,
    envelope,
    evaluated,
)


def _open_late_short(tmp_path, broker):
    """A short that fills below the published entry, as a late copier does.

    The published entry is 3915 and TP1 is 3910. A market that has already
    traded down to 3909 means the copier fills at 3909 - a *better* price for
    a short - but TP1 is now above the fill, so it is no longer a profit
    level: it is a level that would close the trade at a loss.
    """
    broker.bid, broker.ask = 3909.0, 3909.2
    engine, ledger, _ = engine_for(tmp_path, broker)
    result = evaluated()
    engine.execute(result, envelope())
    trade_id = trade_id_for(result.event_key)
    trade = ManagedTrade.from_row(ledger.get_trade(trade_id))
    engine.confirm_fill(trade)
    return engine, ledger, trade_id, trade


def test_a_stop_behind_our_fill_is_never_armed(tmp_path):
    """The stop must not be moved to a level that closes the trade at a loss.

    The price is below our fill, so breakeven is still armable: the stop goes
    to our fill, and the trade stops being a loss.
    """
    broker = FakeBroker()
    engine, ledger, trade_id, trade = _open_late_short(tmp_path, broker)
    assert trade.fill_price == pytest.approx(3909.0), "the fill is the late price"
    assert trade.current_stop == pytest.approx(3925.0), "the published stop"

    # Price is back below our fill (3909) and past TP1 (3910), which the
    # market crossed on the way down.
    broker.bid, broker.ask = 3908.5, 3908.7
    outcome = engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    assert outcome.get("stop_refused") is not True, "the losing stop was not armed"
    assert broker.modify_calls, "the stop was still moved, to breakeven"
    armed = broker.modify_calls[0]["stop_loss"]
    assert armed == pytest.approx(3909.0), (
        "the stop went to our fill (breakeven), not to TP1 behind it")
    assert armed != pytest.approx(3910.0), "TP1 was armed as a losing stop"

    # The trade is still managed: it is still open, and it still has a stop.
    after = ManagedTrade.from_row(ledger.get_trade(trade_id))
    assert after.state == "open"
    assert after.current_stop == pytest.approx(3909.0)
    assert broker.position_book[0].qty == pytest.approx(FIXED_LOTS)

    stages = [(t.get("stage"), t.get("status")) for t in ledger.transitions(trade_id)]
    assert ("tp1", "stop_moved_to_breakeven") in stages


def test_when_breakeven_is_unreachable_the_published_stop_stays(tmp_path):
    """The price has already gone through our fill: there is no scratch left.

    Nothing is armed - not the losing level, and not a breakeven that would
    trigger immediately. The published stop stays, and the trade is still
    managed to its final target.
    """
    broker = FakeBroker()
    engine, ledger, trade_id, _ = _open_late_short(tmp_path, broker)

    # The price has retraced above our fill of 3909, so breakeven is behind
    # the market and cannot be armed for a short.
    broker.bid, broker.ask = 3909.4, 3909.8
    outcome = engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    assert outcome.get("stop_refused") is True
    assert broker.modify_calls == [], "no stop was armed"
    after = ManagedTrade.from_row(ledger.get_trade(trade_id))
    assert after.current_stop == pytest.approx(3925.0), "the published stop stayed"
    assert after.state == "open", "the trade is still managed"

    stages = [(t.get("stage"), t.get("status")) for t in ledger.transitions(trade_id)]
    assert ("tp1", "stop_move_refused") in stages


def test_the_losing_stop_is_recorded_with_its_reason(tmp_path):
    """The refusal is in the ledger, so a human can see why the stop moved."""
    broker = FakeBroker()
    engine, ledger, trade_id, _ = _open_late_short(tmp_path, broker)
    broker.bid, broker.ask = 3908.5, 3908.7
    engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    notes = [t.get("detail", "") for t in ledger.transitions(trade_id)
             if t.get("status") == "stop_moved_to_breakeven"]
    assert notes, "the move is recorded"
    assert "behind our fill" in notes[0]
    assert "3910" in notes[0] and "breakeven" in notes[0]


def test_the_notification_says_the_position_is_still_open(tmp_path):
    """A stop move must not read like a close. It is the opposite of a close."""
    broker = FakeBroker()
    engine, ledger, _ = engine_for(tmp_path, broker)
    result = evaluated()
    engine.execute(result, envelope())
    trade_id = trade_id_for(result.event_key)
    engine.confirm_fill(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    broker.bid, broker.ask = 3909.5, 3909.7
    engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    sent = engine.notifier.sent
    tp1 = [text for text in sent if "TP1 PASSED" in text]
    assert tp1, "the TP1 message was sent"
    assert "still OPEN" in tp1[0]
    assert "$" in tp1[0], "the message states the risk in dollars"


def test_the_brokers_take_profit_closes_the_final_leg(tmp_path):
    """At the final target the broker closes it; the manager must not also close.

    The broker's attached take profit is the exit the plan names. A second
    close from the manager is a second exit for one position: whichever loses
    that race pays the spread, and the ledger records a close that did not
    happen.
    """
    broker = FakeBroker()
    engine, ledger, _ = engine_for(tmp_path, broker)
    result = evaluated()
    engine.execute(result, envelope())
    trade_id = trade_id_for(result.event_key)
    engine.confirm_fill(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    # First pass: price reaches TP1, so the stop moves and the ladder advances.
    broker.bid, broker.ask = 3909.5, 3909.7
    engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    # Second pass: price reaches the final target (3900). For a short the ask
    # is what counts.
    broker.bid, broker.ask = 3899.5, 3899.7
    outcome = engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    assert broker.close_calls == [], "the manager sent a second close"
    assert outcome.get("closed_qty") is None
    assert outcome.get("waiting") is True
    stages = [(t.get("stage"), t.get("status")) for t in ledger.transitions(trade_id)]
    assert ("tp3", "target_reached") in stages


def test_the_manager_takes_over_only_after_the_broker_has_not_filled(tmp_path):
    """A take profit that does not fill is bounded, not waited on forever."""
    broker = FakeBroker()
    engine, ledger, _ = engine_for(tmp_path, broker)
    result = evaluated()
    engine.execute(result, envelope())
    trade_id = trade_id_for(result.event_key)
    engine.confirm_fill(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    broker.bid, broker.ask = 3909.5, 3909.7
    engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))
    broker.bid, broker.ask = 3899.5, 3899.7
    for _ in range(engine.max_target_waits + 2):
        engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    assert broker.close_calls, "the manager closed it after the broker did not"
    stages = [(t.get("stage"), t.get("status")) for t in ledger.transitions(trade_id)]
    assert ("tp3", "target_takeover") in stages
