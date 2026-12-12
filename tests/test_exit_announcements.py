"""The trader's announced exits, used as evidence rather than as orders.

The free channel posts "Tp N hit, +X pip" for every hit. The pip value is a
fingerprint: ten pips per XAUUSD point from his published entry to that target,
which is how an announcement with no symbol, side or message link is matched to
one open trade.

What the announcement is allowed to *do* changed on 2026-12-12, and these tests
pin the new contract:

* It **locks the level it names** by feeding it to the trailing stop as a best
  price seen. The stop then sits a fixed distance behind it, which is behind
  the market by construction.
* It **closes nothing**. Copying his partial exit needs a third of the
  position, a third of 0.02 lots is 0.0067, and the broker's step is 0.01 - so
  the ladder could not be built at the size this account trades. The refusal
  used to stop management of the trade on every announcement.
* It **never freezes a trade**. A level that cannot be locked is recorded and
  left alone; the attached stop still protects the position.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from rade.execution.engine import ManagedTrade, STATE_OPEN, trade_id_for
from rade.execution.ladder import (
    POLICY_TRAIL_PROFIT,
    POLICY_TRAIL_TO_TARGET,
    build_exit_plan,
)
from rade.observer.mirror_pipeline import (
    STATUS_EXIT_ANNOUNCEMENT,
    MessageEnvelope,
    evaluate_message,
    parse_exit_announcement,
)

from tests.test_execution import (  # noqa: F401 - fixtures live with the engine tests
    INSTRUMENT,
    RISK,
    FakeBroker,
    engine_for,
    envelope,
    evaluated,
    evaluated_fixed,
)

#: The live account's lot size. A third of it is below the broker's minimum,
#: which is the whole reason the old copy-the-partial path could not run.
LIVE_LOTS = 0.02


def announcement(text: str, mid: int = 101) -> MessageEnvelope:
    now = datetime.now(timezone.utc)
    return MessageEnvelope("@source", mid, 0, now, now, text)


def open_trade(tmp_path, broker, *, policy=POLICY_TRAIL_PROFIT,
               lots=LIVE_LOTS):
    engine, ledger, _ = engine_for(tmp_path, broker, exit_policy=policy,
                                   fixed_lots=lots)
    result = evaluated_fixed(lots=lots)
    engine.execute(result, envelope())
    trade_id = trade_id_for(result.event_key)
    engine.confirm_fill(ManagedTrade.from_row(ledger.get_trade(trade_id)))
    return engine, ledger, trade_id


def test_the_parser_reads_the_channel_format():
    parsed = parse_exit_announcement("Tp 2 hit, 360 pip koşuyor✅")
    assert parsed == {"legs": [2], "pips": 360.0, "pips_per_point": 10.0}

    parsed = parse_exit_announcement("Tp 1 hit,130pip🚀")
    assert parsed["legs"] == [1]
    assert parsed["pips"] == 130.0

    parsed = parse_exit_announcement("Tp 1,2 hit, +150 pip")
    assert parsed["legs"] == [1, 2]
    assert parsed["pips"] == 150.0

    assert parse_exit_announcement("XAUUSD SELL NOW 3915") is None
    assert parse_exit_announcement("Boooom, great results") is None


def test_an_announcement_is_a_management_event_not_a_recap():
    result = evaluated("Tp 2 hit, 360 pip koşuyor")
    assert result.status == STATUS_EXIT_ANNOUNCEMENT
    assert result.signal["legs"] == [2]
    assert result.signal["pips"] == 360.0


def test_with_the_switch_off_an_announcement_is_stored_as_a_recap(tmp_path):
    """The feature switch gates classification, not just execution.

    Writing the exit_announcement status against a database without migration
    0008 would be rejected by Postgres, the row would never be claimed, and
    the listener cursor would retry the message forever. With the switch off
    the message must land under the status every deployed database accepts.
    """
    from rade.observer.mirror_pipeline import (
        STATUS_IGNORED,
        SQLiteIntentLedger,
        process_once,
    )

    text = "Tp 2 hit, 360 pip koşuyor"
    now = datetime.now(timezone.utc)
    ledger = SQLiteIntentLedger(tmp_path / "l.sqlite")

    off_message = MessageEnvelope("@source", 110, 0, now, now, text)
    on_message = MessageEnvelope("@source", 111, 0, now, now, text)

    off = process_once(off_message, ledger=ledger, instrument=INSTRUMENT,
                       risk=RISK, exit_announcements=False)
    assert off.status == STATUS_IGNORED
    assert "switched off" in off.reason

    on = process_once(on_message, ledger=ledger, instrument=INSTRUMENT,
                      risk=RISK, exit_announcements=True,
                      # Same text, different id: bypass the repeated-call
                      # window, which is not what this test is about.
                      duplicate_window_s=0.0)
    assert on.status == STATUS_EXIT_ANNOUNCEMENT


def test_a_matched_tp1_announcement_locks_the_level_and_closes_nothing(tmp_path):
    """The regression this path was rewritten for.

    At 0.02 lots the old code tried to close a third (0.0067), the ladder
    refused to build, the refusal was read as "the ladder does not match", and
    management of the trade stopped for review. The channel announces a target
    on most calls, so that was a freeze waiting for the next one.
    """
    broker = FakeBroker()
    engine, ledger, trade_id = open_trade(tmp_path, broker)
    assert ManagedTrade.from_row(ledger.get_trade(trade_id)).fill_price == \
        pytest.approx(3915.0)

    # Price is at TP1 (3910) for this short.
    broker.bid, broker.ask = 3909.8, 3910.0
    text = "Tp 1 hit, +50 pip"
    outcome = engine.execute(evaluated_fixed(text, mid=101), announcement(text))

    assert outcome.get("executed") is True
    assert broker.close_calls == [], "nothing is closed: a third of 0.02 is 0.0067"

    trade = ManagedTrade.from_row(ledger.get_trade(trade_id))
    assert trade.state == STATE_OPEN
    assert trade.management_stopped is False, "the announcement must never freeze"
    assert trade.best_price == pytest.approx(3910.0)
    # Stop trails 0.3R behind the announced level: 3910 + 0.3 * 10.
    assert trade.current_stop == pytest.approx(3913.0)
    assert outcome["locked_r"] == pytest.approx(0.2)

    statuses = [t.get("status") for t in ledger.transitions(trade_id)]
    assert "announcement_matched" in statuses
    assert "announcement_closed" not in statuses
    assert any("EXIT LOCKED" in line for line in engine.notifier.sent)


def test_a_tp2_announcement_tightens_the_stop_further(tmp_path):
    broker = FakeBroker()
    engine, ledger, trade_id = open_trade(tmp_path, broker)

    broker.bid, broker.ask = 3909.8, 3910.0
    tp1 = "Tp 1 hit, +50 pip"
    engine.execute(evaluated_fixed(tp1, mid=101), announcement(tp1))
    first = ManagedTrade.from_row(ledger.get_trade(trade_id)).current_stop
    assert first == pytest.approx(3913.0)

    # Price is at TP2 (3905). The stop follows to 3905 + 3.
    broker.bid, broker.ask = 3904.8, 3905.0
    tp2 = "Tp 2 hit, +100 pip"
    outcome = engine.execute(evaluated_fixed(tp2, mid=102), announcement(tp2))

    assert outcome.get("executed") is True
    assert broker.close_calls == []
    trade = ManagedTrade.from_row(ledger.get_trade(trade_id))
    assert trade.current_stop == pytest.approx(3908.0)
    assert trade.current_stop < first, "the stop must move towards the market"
    assert trade.management_stopped is False


def test_the_final_announcement_leaves_the_broker_target_to_close(tmp_path):
    broker = FakeBroker()
    engine, ledger, trade_id = open_trade(tmp_path, broker)

    broker.bid, broker.ask = 3899.8, 3900.0
    text = "Tp 3 hit, +150 pip"
    outcome = engine.execute(evaluated_fixed(text, mid=101), announcement(text))

    assert outcome.get("executed") is True
    assert broker.close_calls == []
    trade = ManagedTrade.from_row(ledger.get_trade(trade_id))
    assert trade.plan.final_target == pytest.approx(3900.0)
    assert trade.current_stop == pytest.approx(3903.0)


def test_an_unmatched_pip_value_changes_nothing(tmp_path):
    broker = FakeBroker()
    engine, ledger, trade_id = open_trade(tmp_path, broker)
    before = ManagedTrade.from_row(ledger.get_trade(trade_id))

    text = "Tp 1 hit, +999 pip"
    outcome = engine.execute(evaluated_fixed(text, mid=101), announcement(text))

    assert outcome.get("executed") is False
    assert "no open trade matched" in outcome["reason"]
    assert broker.close_calls == []
    after = ManagedTrade.from_row(ledger.get_trade(trade_id))
    assert after.state == before.state
    assert after.current_stop == before.current_stop
    assert after.best_price == before.best_price


def test_a_repeated_announcement_does_not_move_the_stop_again(tmp_path):
    broker = FakeBroker()
    engine, ledger, trade_id = open_trade(tmp_path, broker)

    broker.bid, broker.ask = 3909.8, 3910.0
    text = "Tp 1 hit, +50 pip"
    engine.execute(evaluated_fixed(text, mid=101), announcement(text))
    moves = len(broker.modify_calls)

    repeat = engine.execute(evaluated_fixed(text, mid=102),
                            announcement(text, mid=102))

    assert repeat.get("executed") is True
    assert "not beyond the best price" in repeat["reason"]
    assert len(broker.modify_calls) == moves


def test_a_stale_announcement_never_arms_a_stop_in_front_of_the_market(tmp_path):
    """The price can be back above the announced target when the message lands.

    A stop placed from that level would sit on the wrong side of the market and
    the broker would refuse it, or worse, fire it. The attached stop is left
    alone and the next pass tries again.
    """
    broker = FakeBroker()
    engine, ledger, trade_id = open_trade(tmp_path, broker)

    # Price has retraced to 3914, above TP2 (3905), when TP2 is announced.
    broker.bid, broker.ask = 3913.8, 3914.0
    text = "Tp 2 hit, +100 pip"
    outcome = engine.execute(evaluated_fixed(text, mid=101), announcement(text))

    assert outcome.get("executed") is True
    assert "does not justify a stop move" in outcome["reason"]
    trade = ManagedTrade.from_row(ledger.get_trade(trade_id))
    assert trade.current_stop == pytest.approx(3925.0), "the original stop stands"
    assert broker.modify_calls == []
    assert trade.management_stopped is False


def test_a_trade_on_an_older_policy_records_the_level_and_does_not_freeze(tmp_path):
    """A trade opened before the policy change still has to survive an announcement.

    ``trail_to_target`` moves its stop when the *quote* passes a target. The
    announcement is recorded, nothing is closed and nothing is stopped for
    review: the position is protected by the stop and target already attached.
    """
    broker = FakeBroker()
    engine, ledger, trade_id = open_trade(tmp_path, broker,
                                          policy=POLICY_TRAIL_TO_TARGET)

    broker.bid, broker.ask = 3909.8, 3910.0
    text = "Tp 1 hit, +50 pip"
    outcome = engine.execute(evaluated_fixed(text, mid=101), announcement(text))

    assert outcome.get("executed") is True
    assert outcome["locked_r"] is None
    assert "moves the stop by price" in outcome["reason"]
    trade = ManagedTrade.from_row(ledger.get_trade(trade_id))
    assert trade.management_stopped is False
    assert trade.state == STATE_OPEN
    assert broker.close_calls == []


def test_a_fingerprint_tie_goes_to_the_oldest_open_trade(tmp_path):
    """The copier and the shadow measurement must attribute ties the same way.

    Two open trades with identical geometry make the pip value ambiguous. The
    rule, in both the engine and the shadow observer, is oldest-first: the
    trader works his calls in order. If the two paths ever disagreed, the
    weekly decision would be built on mismatched attribution.
    """
    broker = FakeBroker()
    engine, ledger, _ = engine_for(tmp_path, broker)
    now = datetime.now(timezone.utc)

    older = evaluated(mid=200)
    newer = evaluated(mid=201)
    for result, age in ((older, timedelta(minutes=10)),
                        (newer, timedelta(minutes=2))):
        signal = result.signal
        plan = build_exit_plan(
            side=signal["side"], entry=signal["published_entry"],
            stop=signal["stop_loss"], targets=signal["take_profits"],
            size=result.order_intent["size_lots"], lot_step=0.01, min_lot=0.01)
        trade = ManagedTrade(
            trade_id=trade_id_for(result.event_key), event_key=result.event_key,
            channel="@source", message_id=result.signal["message_id"], revision=0,
            symbol="XAUUSD", side=signal["side"],
            size=result.order_intent["size_lots"],
            entry=signal["published_entry"], stop=signal["stop_loss"],
            targets=signal["take_profits"], plan=plan,
            current_stop=signal["stop_loss"], state="open",
            created_at=(now - age).isoformat())
        ledger.open_trade(trade.to_row())

    text = "Tp 1 hit, +50 pip"
    matched = engine._match_announcement([1], 50.0, announcement(text, mid=301))

    assert matched is not None
    assert matched.trade_id == trade_id_for(older.event_key), \
        "the tie went to the newer trade"
