"""Phase 2: copy the trader's announced exits, not just his entries.

The free channel posts "Tp N hit, +X pip" for every hit. The pipeline used to
throw all of them away as recaps, so the bot invented its own exit from the
price ladder while the trader was telling us exactly what he did. The pip value
is a fingerprint: ten pips per XAUUSD point from his published entry to that
target.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from rade.execution.engine import ManagedTrade, STATE_PARTIAL, trade_id_for
from rade.execution.ladder import build_exit_plan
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
)


def announcement(text: str, mid: int = 101) -> MessageEnvelope:
    now = datetime.now(timezone.utc)
    return MessageEnvelope("@source", mid, 0, now, now, text)


def open_short(tmp_path, broker):
    engine, ledger, _ = engine_for(tmp_path, broker)
    result = evaluated()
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
    assert parse_exit_announcement("Boooooom, great results") is None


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


def test_a_matched_tp1_announcement_banks_a_third_and_moves_to_breakeven(tmp_path):
    broker = FakeBroker()
    engine, ledger, trade_id = open_short(tmp_path, broker)
    fill = ManagedTrade.from_row(ledger.get_trade(trade_id)).fill_price
    assert fill == pytest.approx(3915.0)

    # Price is at TP1 (3910) for this short.
    broker.bid, broker.ask = 3909.8, 3910.0
    text = "Tp 1 hit, +50 pip"
    outcome = engine.execute(evaluated(text, mid=101), announcement(text))

    assert outcome.get("executed") is True
    assert len(broker.close_calls) == 1
    assert broker.close_calls[0]["qty"] == pytest.approx(0.01)
    trade = ManagedTrade.from_row(ledger.get_trade(trade_id))
    assert trade.state == STATE_PARTIAL
    assert trade.plan.policy == "three_targets"
    assert trade.legs_done == 1
    assert trade.current_stop == pytest.approx(fill), "the remainder is at breakeven"
    statuses = [t.get("status") for t in ledger.transitions(trade_id)]
    assert "announcement_matched" in statuses
    assert "announcement_closed" in statuses
    assert any("EXIT COPIED" in text for text in engine.notifier.sent)


def test_an_unmatched_pip_value_changes_nothing(tmp_path):
    broker = FakeBroker()
    engine, ledger, trade_id = open_short(tmp_path, broker)
    before = ManagedTrade.from_row(ledger.get_trade(trade_id))

    text = "Tp 1 hit, +999 pip"
    outcome = engine.execute(evaluated(text, mid=101), announcement(text))

    assert outcome.get("executed") is False
    assert "no open trade matched" in outcome["reason"]
    assert broker.close_calls == []
    after = ManagedTrade.from_row(ledger.get_trade(trade_id))
    assert after.state == before.state
    assert after.legs_done == before.legs_done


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


def test_a_tp2_announcement_catches_up_both_legs(tmp_path):
    broker = FakeBroker()
    engine, ledger, trade_id = open_short(tmp_path, broker)

    # Price is at TP2 (3905). The TP1 announcement was missed, so catching up
    # closes both thirds before the stop moves to TP1.
    broker.bid, broker.ask = 3904.8, 3905.0
    text = "Tp 2 hit, +100 pip"
    outcome = engine.execute(evaluated(text, mid=101), announcement(text))

    assert outcome.get("executed") is True
    assert [call["qty"] for call in broker.close_calls] == [pytest.approx(0.01)] * 2
    trade = ManagedTrade.from_row(ledger.get_trade(trade_id))
    assert trade.state == STATE_PARTIAL
    assert trade.legs_done == 2
    assert trade.current_stop == pytest.approx(3910.0)


def test_a_final_announcement_lets_the_broker_close_the_remainder(tmp_path):
    broker = FakeBroker()
    engine, ledger, trade_id = open_short(tmp_path, broker)

    broker.bid, broker.ask = 3899.8, 3900.0
    text = "Tp 3 hit, +150 pip"
    outcome = engine.execute(evaluated(text, mid=101), announcement(text))

    assert outcome.get("executed") is True
    # TP1 and TP2 were never announced to us, so the catch-up closes those two
    # thirds. The final third is the attached broker target; no third close.
    assert [call["qty"] for call in broker.close_calls] == [pytest.approx(0.01)] * 2
    trade = ManagedTrade.from_row(ledger.get_trade(trade_id))
    assert trade.state == STATE_PARTIAL  # the position is still open at the broker
    assert trade.current_stop == pytest.approx(3910.0)
    statuses = [t.get("status") for t in ledger.transitions(trade_id)]
    assert "announcement_matched" in statuses
    assert "target_reached" in statuses
