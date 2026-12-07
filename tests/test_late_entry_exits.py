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

from datetime import datetime, timezone

import pytest

from rade.execution.broker import BrokerQuote
from rade.execution.engine import ManagedTrade, trade_id_for

from tests.test_execution import (  # noqa: F401 - fixtures live with the engine tests
    FIXED_LOTS,
    FakeBroker,
    engine_for,
    envelope,
    evaluated,
)

#: A call whose first two targets sit close to the entry, so a fill can land
#: just past TP2 without dragging the stop distance past the risk ceiling.
#: The stop move lives at TP2 (3912) now, so this is the target a late fill has
#: to overshoot for the refusal machinery to be reachable at all.
LATE_TARGETS = ("XAUUSD SELL NOW 3915\nSl : 3925\n"
                "Tp : 3914\nTp : 3912\nTp : 3900")


def _open_late_short(tmp_path, broker):
    """A short that fills below the published entry, as a late copier does.

    The published entry is 3915 and TP2 is 3912. A market that has already
    traded down to 3911 means the copier fills at 3911 - a *better* price for
    a short - but TP2 is now above the fill, so breakeven sits behind the
    market and the planned stop move cannot arm.
    """
    broker.bid, broker.ask = 3911.0, 3911.2
    # Every test in this file is about what happens *after* a late fill. The
    # entry floor refuses this particular entry outright now (r = 0.79), which
    # is the point of the floor - but a late fill still happens whenever the
    # quote passes and the fill slips, and that is what these tests cover.
    engine, ledger, _ = engine_for(tmp_path, broker, min_entry_r=0.0)
    result = evaluated(LATE_TARGETS)
    engine.execute(result, envelope(LATE_TARGETS))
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
    assert trade.fill_price == pytest.approx(3911.0), "the fill is the late price"
    assert trade.current_stop == pytest.approx(3925.0), "the published stop"

    # Price is back below our fill (3911) and past TP2 (3912), which the
    # market crossed on the way down.
    broker.bid, broker.ask = 3910.5, 3910.7
    outcome = engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    assert outcome.get("stop_refused") is not True, "the losing stop was not armed"
    assert broker.modify_calls, "the stop was still moved, to breakeven"
    armed = broker.modify_calls[0]["stop_loss"]
    assert armed == pytest.approx(3911.0), (
        "the stop went to our fill (breakeven), not to a target behind it")
    assert armed != pytest.approx(3912.0), "a target was armed as a losing stop"

    # The trade is still managed: it is still open, and it still has a stop.
    after = ManagedTrade.from_row(ledger.get_trade(trade_id))
    assert after.state == "open"
    assert after.current_stop == pytest.approx(3911.0)
    assert broker.position_book[0].qty == pytest.approx(FIXED_LOTS)

    stages = [(t.get("stage"), t.get("status")) for t in ledger.transitions(trade_id)]
    assert ("tp2", "stop_moved_to_breakeven") in stages

def test_when_breakeven_is_unreachable_the_published_stop_stays(tmp_path):
    """The price has already gone through our fill: there is no scratch left.

    Nothing is armed - not the losing level, and not a breakeven that would
    trigger immediately. The published stop stays, and the trade is still
    managed to its final target.
    """
    broker = FakeBroker()
    engine, ledger, trade_id, _ = _open_late_short(tmp_path, broker)

    # The price has retraced above our fill of 3911, so breakeven is behind
    # the market and cannot be armed for a short.
    broker.bid, broker.ask = 3911.4, 3911.8
    outcome = engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    assert outcome.get("stop_refused") is True
    assert broker.modify_calls == [], "no stop was armed"
    after = ManagedTrade.from_row(ledger.get_trade(trade_id))
    assert after.current_stop == pytest.approx(3925.0), "the published stop stayed"
    assert after.state == "open", "the trade is still managed"

    stages = [(t.get("stage"), t.get("status")) for t in ledger.transitions(trade_id)]
    assert ("tp2", "stop_move_refused") in stages

def test_the_stop_move_is_recorded_without_claiming_a_rescue(tmp_path):
    """The ledger says where the stop went, and does not invent a fault.

    `hold_to_final` now asks for breakeven at the first target, so nothing is
    rescued on an ordinary trade. The wording has to say that: telling an
    operator a level "is behind our fill" when it *is* the fill is how a log
    teaches people to stop reading it.
    """
    broker = FakeBroker()
    engine, ledger, trade_id, _ = _open_late_short(tmp_path, broker)
    broker.bid, broker.ask = 3910.5, 3910.7
    engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    notes = [t.get("detail", "") for t in ledger.transitions(trade_id)
             if t.get("status") == "stop_moved_to_breakeven"]
    assert notes, "the move is recorded"
    assert "behind our fill" not in notes[0], (
        f"an ordinary breakeven move was described as a rescue: {notes[0]!r}")
    assert "breakeven" in notes[0]
    assert "3900" in notes[0], "the final target the trade is still held for"

def test_a_level_really_behind_the_fill_is_still_described_as_a_rescue(tmp_path):
    """The other policy still asks for TP1, which a late fill has passed.

    `hold_to_final` no longer produces this, but the three-target ladder is
    still selectable and its TP2 leg moves the stop to TP1. The wording has to
    stay honest there, or the branch becomes a place where a loss is hidden.
    """
    broker = FakeBroker()
    engine, ledger, trade_id, trade = _open_late_short(tmp_path, broker)
    leg = trade.plan.legs[0]
    engine._repair_losing_stop(
        trade, leg, broker.position_book[0], BrokerQuote(3910.5, 3910.7, datetime.now(timezone.utc)),
        old_stop=trade.current_stop, fill=3911.0, refused_stop=3912.0)

    notes = [t.get("detail", "") for t in ledger.transitions(trade_id)
             if t.get("status") == "stop_moved_to_breakeven"]
    assert notes, "the move is recorded"
    assert "behind our fill" in notes[0]
    assert "3912" in notes[0], "the level that was refused is named"

def test_the_notification_says_the_position_is_still_open(tmp_path):
    """A stop move must not read like a close. It is the opposite of a close."""
    broker = FakeBroker()
    engine, ledger, _ = engine_for(tmp_path, broker)
    result = evaluated()
    engine.execute(result, envelope())
    trade_id = trade_id_for(result.event_key)
    engine.confirm_fill(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    broker.bid, broker.ask = 3904.5, 3904.7
    engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    sent = engine.notifier.sent
    tp2 = [text for text in sent if "TP2 PASSED" in text]
    assert tp2, "the TP2 message was sent"
    assert "still OPEN" in tp2[0]
    assert "$" in tp2[0], "the message states the risk in dollars"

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

    # First pass: price reaches TP2, so the stop moves and the ladder advances.
    broker.bid, broker.ask = 3904.5, 3904.7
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

    broker.bid, broker.ask = 3904.5, 3904.7
    engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))
    broker.bid, broker.ask = 3899.5, 3899.7
    for _ in range(engine.max_target_waits + 2):
        engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    assert broker.close_calls, "the manager closed it after the broker did not"
    stages = [(t.get("stage"), t.get("status")) for t in ledger.transitions(trade_id)]
    assert ("tp3", "target_takeover") in stages

def test_breakeven_is_not_armed_inside_the_spread(tmp_path):
    """A stop a few ticks from the mark is a market exit, not a stop.

    Trade 19617 is the case: filled at 3662.91, the breakeven stop was armed at
    that level while the bid was 3662.95 - four hundredths away - and the next
    tick closed the position at 3662.77, seventy seconds after entry. The
    trader's call then ran to TP3. A level that close is not protection, so the
    move waits for room instead of arming it.
    """
    broker = FakeBroker()
    engine, ledger, trade_id, trade = _open_late_short(tmp_path, broker)

    # Our fill is 3911.0. The ask is 3910.95: five hundredths of room, while
    # the spread is twenty. The level is on the right side of the market, so
    # the old code armed it.
    broker.bid, broker.ask = 3910.75, 3910.95
    outcome = engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    assert broker.modify_calls == [], "a stop inside the spread was armed"
    assert outcome.get("waiting") is True
    after = ManagedTrade.from_row(ledger.get_trade(trade_id))
    assert after.current_stop == pytest.approx(3925.0), "the published stop stays"
    assert after.state == "open"

    stages = [(t.get("stage"), t.get("status")) for t in ledger.transitions(trade_id)]
    assert ("tp2", "stop_waiting") in stages
    assert ("tp2", "stop_moved_to_breakeven") not in stages

def test_the_wait_ends_when_the_market_makes_room(tmp_path):
    """Waiting is not a refusal: once there is a spread of room it is armed."""
    broker = FakeBroker()
    engine, ledger, trade_id, trade = _open_late_short(tmp_path, broker)

    broker.bid, broker.ask = 3910.75, 3910.95
    engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))
    assert broker.modify_calls == []

    # The market moves half a point away from the fill: room is now 0.5.
    broker.bid, broker.ask = 3910.30, 3910.50
    engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    assert broker.modify_calls, "the stop was never armed once there was room"
    assert broker.modify_calls[0]["stop_loss"] == pytest.approx(3911.0)

def test_a_modification_that_reports_failure_but_applied_is_recorded(tmp_path):
    """The broker's levels decide, not the call's boolean.

    On 2026-12-03 09:31:55 the broker answered the modification with a
    Cloudflare 1015 page. The SDK returned False, the engine logged "the broker
    refused the breakeven stop", and the position was then closed on that very
    stop. A refusal that is really an applied change leaves the manager blind
    to the stop it is exposed to.
    """
    broker = FakeBroker()
    engine, ledger, trade_id, trade = _open_late_short(tmp_path, broker)

    broker.mislead_modify = True
    broker.bid, broker.ask = 3910.30, 3910.50
    outcome = engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    assert broker.modify_calls, "the modification was attempted"
    assert outcome.get("stop_moved") is True
    stages = [(t.get("stage"), t.get("status")) for t in ledger.transitions(trade_id)]
    assert ("tp2", "stop_moved_to_breakeven") in stages
    assert not any(status == "stop_deferred" for _, status in stages)
    after = ManagedTrade.from_row(ledger.get_trade(trade_id))
    assert after.current_stop == pytest.approx(3911.0)

def test_waiting_is_not_reported_as_a_stop_that_moved(tmp_path):
    """A leg that has not been applied must not advance the ladder.

    The operator reads "[TP2 PASSED] the stop moved to X" as fact. Sending it
    when the move is still waiting for room would describe a stop that does not
    exist at the broker.
    """
    broker = FakeBroker()
    engine, ledger, trade_id, trade = _open_late_short(tmp_path, broker)

    broker.bid, broker.ask = 3910.75, 3910.95
    engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    after = ManagedTrade.from_row(ledger.get_trade(trade_id))
    assert after.legs_done == 0, "the ladder advanced on a move that did not happen"
    assert not any("TP2 PASSED" in text for text in engine.notifier.sent)

def test_a_refused_stop_says_so_instead_of_claiming_a_move(tmp_path):
    """The refusal has its own message, and it is sent once."""
    broker = FakeBroker()
    engine, ledger, trade_id, _ = _open_late_short(tmp_path, broker)

    broker.bid, broker.ask = 3911.4, 3911.8
    engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))
    engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    assert not any("TP2 PASSED" in text for text in engine.notifier.sent)
    refused = [text for text in engine.notifier.sent if "STOP NOT MOVED" in text]
    assert len(refused) == 1, "the refusal was announced more than once"
    assert "still OPEN" in refused[0]
    # The message must say what to do about it. On 2026-12-07 it said only that
    # the stop had not moved, and the operator read that as a fault and closed
    # the position by hand - which cost $13.66 on a trade that then ran to
    # within 1.73 points of its final target.
    assert "not a fault" in refused[0], (
        "the refusal reads like a fault; it is the plan working")
    assert "needs no action" in refused[0], (
        "the message does not tell the operator to leave the position alone")
    assert "Leave it to its stop" in refused[0]
    after = ManagedTrade.from_row(ledger.get_trade(trade_id))
    assert after.legs_done == 0
    assert after.current_stop == pytest.approx(3925.0)

# ---------------------------------------------------------------------------
# D2 - the wait has a deadline, and what happens when it passes
# ---------------------------------------------------------------------------

def test_the_wait_gives_up_after_the_deadline(tmp_path):
    """Waiting is safe but it is not protection.

    With no deadline a wide spread leaves the stop where the plan put it - a
    full 1R away - for as long as the spread stays wide. After the deadline the
    stop is armed one spread behind the fill: outside the spread, so the next
    tick cannot take it, and a fraction of a point from breakeven rather than a
    whole R.
    """
    broker = FakeBroker()
    engine, ledger, trade_id, trade = _open_late_short(tmp_path, broker)
    engine.stop_wait_s = 0.0          # the deadline has already passed

    # Five hundredths of room against a twenty-hundredths spread.
    broker.bid, broker.ask = 3910.75, 3910.95
    outcome = engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    assert broker.modify_calls, "the stop was never armed"
    armed = broker.modify_calls[0]["stop_loss"]
    buffer = 3910.95 - 3910.75
    # A short's stop sits above the fill; "behind" it is a fraction of a point.
    assert armed == pytest.approx(trade.fill_price + buffer), (
        f"armed at {armed}, expected one spread behind the fill of {trade.fill_price}")
    assert armed > trade.fill_price, "the stop went to a losing level on the wrong side"
    assert outcome.get("waiting") is not True

    stages = [(t.get("stage"), t.get("status")) for t in ledger.transitions(trade_id)]
    assert ("tp2", "stop_armed_behind_fill") in stages
    after = ManagedTrade.from_row(ledger.get_trade(trade_id))
    assert after.current_stop == pytest.approx(armed)
    assert after.state == "open"

def test_before_the_deadline_it_still_waits(tmp_path):
    """The deadline must not cut a wait short that has only just begun."""
    broker = FakeBroker()
    engine, ledger, trade_id, trade = _open_late_short(tmp_path, broker)
    assert engine.stop_wait_s == pytest.approx(600.0), "the default changed"

    broker.bid, broker.ask = 3910.75, 3910.95
    outcome = engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    assert broker.modify_calls == []
    assert outcome.get("waiting") is True
    stages = [(t.get("stage"), t.get("status")) for t in ledger.transitions(trade_id)]
    assert ("tp2", "stop_armed_behind_fill") not in stages

def test_the_deadline_is_measured_from_the_first_wait(tmp_path):
    """Not from the last pass: the clock starts when the move was first wanted."""
    broker = FakeBroker()
    engine, ledger, trade_id, trade = _open_late_short(tmp_path, broker)
    broker.bid, broker.ask = 3910.75, 3910.95

    engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))
    waited = engine._stop_wait_elapsed_s(trade, engine._next_leg(
        ManagedTrade.from_row(ledger.get_trade(trade_id))))

    assert waited >= 0.0
    assert waited < 5.0, f"the wait reported {waited}s on its first pass"

# ---------------------------------------------------------------------------
# B5 - the stop buffer must not collapse on one bad quote
# ---------------------------------------------------------------------------

def _quote(bid: float, ask: float) -> BrokerQuote:
    return BrokerQuote(bid=bid, ask=ask, quoted_at=datetime.now(timezone.utc))

def test_a_locked_quote_does_not_collapse_the_stop_buffer(tmp_path):
    """A crossed or locked book reports a spread of zero.

    A zero buffer would arm a stop at the fill - which is exactly the failure
    that closed 19617 seventy seconds after it filled. The median of recent
    readings is a floor under the current one, so one glitched quote cannot
    shrink the buffer to a tick.
    """
    engine, _ledger, _broker = engine_for(tmp_path, FakeBroker())
    for _ in range(10):
        engine._stop_buffer(_quote(3910.75, 3910.95))     # a spread of 0.20

    buffer = engine._stop_buffer(_quote(3909.00, 3909.00))  # locked: spread 0

    assert buffer == pytest.approx(0.20), (
        f"a locked quote shrank the buffer to {buffer}")

def test_a_genuinely_wide_quote_still_raises_the_buffer(tmp_path):
    """The median is a floor, not a ceiling: a real widening must be respected.

    Understating the buffer arms a stop inside the spread, which is the
    expensive mistake. Overstating it only delays the move, and the deadline
    now bounds that delay.
    """
    engine, _ledger, _broker = engine_for(tmp_path, FakeBroker())
    for _ in range(10):
        engine._stop_buffer(_quote(3910.75, 3910.95))

    buffer = engine._stop_buffer(_quote(3908.20, 3909.40))   # spread 1.20

    assert buffer == pytest.approx(1.20), (
        f"a wide market was ignored: buffer {buffer}")

def test_the_buffer_never_falls_below_one_tick(tmp_path):
    engine, _ledger, _broker = engine_for(tmp_path, FakeBroker())

    buffer = engine._stop_buffer(_quote(3908.75, 3908.75))

    assert buffer > 0, "a zero buffer is a stop at the fill"
