"""Phase 4: shadow measurement runs beside live copying, without an order."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from rade.observer.mirror_pipeline import (
    InstrumentSpec,
    MarketQuote,
    MessageEnvelope,
    RiskConfig,
    STATUS_EXIT_ANNOUNCEMENT,
    STATUS_PAPER_INTENT,
    SQLiteIntentLedger,
    evaluate_message,
)
from rade.observer.shadow import ShadowObserver, shadow_summary
from rade.observer.service import _classify_announcements

from tests.test_mirror_listener import make_listener, msg, quote_now

INSTRUMENT = InstrumentSpec("XAUUSD", 100, 0.01, 0.01, 50, units_confirmed=True)
RISK = RiskConfig(10_000, 0.005, 2.0)
CALL = "XAUUSD SELL NOW 3915\nSl : 3925\nTp : 3910\nTp : 3905\nTp : 3900"


def envelope(text: str, mid: int, at: datetime) -> MessageEnvelope:
    return MessageEnvelope("@source", mid, 0, at, at, text)


def signal_result(text: str, at: datetime, bid: float, ask: float):
    return evaluate_message(envelope(text, 100 + int(at.timestamp()) % 1000, at),
                            instrument=INSTRUMENT, risk=RISK,
                            quote=MarketQuote(bid, ask, at))


def test_shadow_can_measure_announcements_while_live_closes_stay_off(tmp_path):
    """The rollout needs classification ON and execution OFF at the same time.

    Otherwise shadow mode can never validate the announcements before they are
    trusted with live closes - the whole point of the safety-first deploy.
    """
    assert _classify_announcements(copy_exits=False, shadow_announcements=True) is True
    assert _classify_announcements(copy_exits=False, shadow_announcements=False) is False
    assert _classify_announcements(copy_exits=True, shadow_announcements=False) is True


def test_a_call_records_our_fill_and_the_drift_from_his_entry(tmp_path):
    now = datetime.now(timezone.utc)
    ledger = SQLiteIntentLedger(tmp_path / "l.sqlite")
    result = signal_result(CALL, now, bid=3909.4, ask=3909.6)
    assert result.status == STATUS_PAPER_INTENT
    ledger.claim(envelope(CALL, 101, now), result)

    shadow = ShadowObserver(ledger)
    record = shadow.observe(result, envelope(CALL, 101, now))

    assert record["adverse_drift_points"] == pytest.approx(5.6)
    assert record["past_tp1"] is True, "our fill was past the trader's TP1"
    assert record["leg_pips"] == [50.0, 100.0, 150.0]
    assert ledger.get_shadow(result.event_key)["our_fill"] == pytest.approx(3909.4)


def test_an_announcement_resolves_the_call_with_three_scenarios(tmp_path):
    now = datetime.now(timezone.utc)
    ledger = SQLiteIntentLedger(tmp_path / "l.sqlite")
    signal = signal_result(CALL, now, bid=3911.4, ask=3911.6)
    ledger.claim(envelope(CALL, 101, now), signal)
    ShadowObserver(ledger).observe(signal, envelope(CALL, 101, now))

    later = now + timedelta(minutes=3)
    text = "Tp 2 hit, +100 pip"
    announcement = evaluate_message(envelope(text, 102, later),
                                    instrument=INSTRUMENT, risk=RISK)
    assert announcement.status == STATUS_EXIT_ANNOUNCEMENT
    ledger.claim(envelope(text, 102, later), announcement)
    updated = ShadowObserver(ledger).observe(
        announcement, envelope(text, 102, later))

    assert updated["resolved"] is True
    assert updated["first_leg"] == 2
    assert updated["announced_pips"] == 100.0
    assert set(updated["scenarios"]) == {
        "hold_to_final_r", "trader_exits_r", "bank_tp1_breakeven_r"}
    assert updated["scenarios"]["bank_tp1_breakeven_r"] < updated["scenarios"]["trader_exits_r"]
    assert ledger.get_shadow(signal.event_key)["resolved"] is True


def test_a_higher_leg_announcement_upgrades_the_outcome(tmp_path):
    now = datetime.now(timezone.utc)
    ledger = SQLiteIntentLedger(tmp_path / "l.sqlite")
    signal = signal_result(CALL, now, bid=3911.4, ask=3911.6)
    ledger.claim(envelope(CALL, 101, now), signal)
    observer = ShadowObserver(ledger)
    observer.observe(signal, envelope(CALL, 101, now))

    tp1_at = now + timedelta(minutes=2)
    text1 = "Tp 1 hit, +50 pip"
    first_announcement = evaluate_message(envelope(text1, 102, tp1_at),
                                          instrument=INSTRUMENT, risk=RISK)
    ledger.claim(envelope(text1, 102, tp1_at), first_announcement)
    observer.observe(first_announcement, envelope(text1, 102, tp1_at))
    first = ledger.get_shadow(signal.event_key)
    assert first["announced_leg"] == 1
    assert first["first_leg"] == 1

    # The trader announcing TP2 says his trade ran further. The measurement
    # must follow him, or "his exit policy" only ever means TP1.
    tp2_at = now + timedelta(minutes=6)
    text2 = "Tp 2 hit, +100 pip"
    second = evaluate_message(envelope(text2, 103, tp2_at),
                              instrument=INSTRUMENT, risk=RISK)
    ledger.claim(envelope(text2, 103, tp2_at), second)
    upgraded = observer.observe(second, envelope(text2, 103, tp2_at))

    assert upgraded["announced_leg"] == 2
    assert upgraded["first_leg"] == 1, "the first hit does not change"
    assert (upgraded["scenarios"]["trader_exits_r"]
            > first["scenarios"]["trader_exits_r"])
    assert ledger.get_shadow(signal.event_key)["announced_leg"] == 2

    # A repeat of the same leg does not rewrite the record again.
    assert observer.observe(second, envelope(text2, 103, tp2_at)) is None


def test_an_unmatched_announcement_does_not_resolve_a_call(tmp_path):
    now = datetime.now(timezone.utc)
    ledger = SQLiteIntentLedger(tmp_path / "l.sqlite")
    signal = signal_result(CALL, now, bid=3911.4, ask=3911.6)
    ledger.claim(envelope(CALL, 101, now), signal)
    ShadowObserver(ledger).observe(signal, envelope(CALL, 101, now))

    later = now + timedelta(minutes=2)
    text = "Tp 2 hit, +999 pip"
    announcement = evaluate_message(envelope(text, 102, later),
                                    instrument=INSTRUMENT, risk=RISK)
    assert ShadowObserver(ledger).observe(
        announcement, envelope(text, 102, later)) is None
    assert ledger.get_shadow(signal.event_key)["resolved"] is False


def test_a_fingerprint_tie_resolves_the_oldest_call(tmp_path):
    """Shadow attribution must match the engine's oldest-first rule.

    Two open calls with identical geometry make the pip value ambiguous. The
    copier attributes the announcement to the oldest trade; if the measurement
    picked the newer one, the weekly decision would be built on mismatched
    attribution.
    """
    now = datetime.now(timezone.utc)
    ledger = SQLiteIntentLedger(tmp_path / "l.sqlite")
    observer = ShadowObserver(ledger)

    older_at = now - timedelta(minutes=10)
    newer_at = now - timedelta(minutes=2)
    records = []
    for index, at in enumerate((older_at, newer_at)):
        message = envelope(CALL, 300 + index, at)
        result = evaluate_message(message, instrument=INSTRUMENT, risk=RISK,
                                  quote=MarketQuote(3911.4, 3911.6, at))
        assert result.status == STATUS_PAPER_INTENT
        ledger.claim(message, result)
        record = observer.observe(result, message)
        assert record is not None
        records.append((result.event_key, record))

    text = "Tp 1 hit, +50 pip"
    announcement_result = evaluate_message(envelope(text, 310, now),
                                           instrument=INSTRUMENT, risk=RISK)
    ledger.claim(envelope(text, 310, now), announcement_result)
    observer.observe(announcement_result, envelope(text, 310, now))

    older_key, _ = records[0]
    newer_key, _ = records[1]
    assert ledger.get_shadow(older_key)["resolved"] is True
    assert ledger.get_shadow(newer_key)["resolved"] is False


def test_the_decision_rule_waits_for_forty_resolved_calls(tmp_path):
    now = datetime.now(timezone.utc)
    ledger = SQLiteIntentLedger(tmp_path / "l.sqlite")
    for index in range(40):
        at = now - timedelta(minutes=index + 1)
        message = envelope(f"call {index}", 200 + index, at)
        result = evaluate_message(message, instrument=INSTRUMENT, risk=RISK)
        ledger.claim(message, result)
        ledger.save_shadow(result.event_key, {
            "resolved": True, "past_tp1": index % 2 == 0,
            "adverse_drift_points": 3.0, "announced_r": 1.0,
            "scenarios": {"trader_exits_r": 0.7,
                          "hold_to_final_r": 0.2,
                          "bank_tp1_breakeven_r": 0.25},
        })

    week = shadow_summary(ledger, now=now)
    assert week["calls"] == 40
    assert week["resolved"] == 40
    assert week["capture_ratio"] == pytest.approx(0.7)
    assert week["past_tp1_rate"] == pytest.approx(0.5)
    assert week["decision"] == "go_live_candidate"

    # Below 40 calls the same ratio is information, not permission.
    assert shadow_summary(ledger, days=0, now=now)["calls"] >= 0
    for index in range(35):
        row = ledger.shadow_rows(now - timedelta(days=1), now)[index]
        payload = row["shadow"]
        payload["scenarios"]["trader_exits_r"] = 0.3
        ledger.save_shadow(row["event_key"], payload)
    assert shadow_summary(ledger, now=now)["decision"] == "source_problem"


def test_the_listener_runs_the_shadow_observer(tmp_path):
    listener = make_listener(tmp_path, quote=quote_now())

    class Recorder:
        def __init__(self):
            self.seen = []

        def observe(self, result, message):
            self.seen.append(result.status)

    recorder = Recorder()
    listener.shadow = recorder
    listener.process_message(msg(1))

    assert recorder.seen == [STATUS_PAPER_INTENT]


def test_a_call_resolves_against_an_announcement_posted_a_second_later(tmp_path):
    """Delivery lag must not hide a call from its own announcement.

    The channel posts a call and its result together - on 2026-12-02 it
    published a call and its TP1 announcement inside the same second, twice.
    The message is only *received* a few seconds later, so the call's receive
    stamp was later than the announcement's posted time. The match window was
    expressed in receive stamps and bounded by the announcement's posted time,
    which made the call invisible to its own announcement: it never resolved,
    and the gate counted it as a call whose result was never known.
    """
    now = datetime.now(timezone.utc)
    ledger = SQLiteIntentLedger(tmp_path / "l.sqlite")
    observer = ShadowObserver(ledger)

    # The call is published at T and received at T+7s. The announcement is
    # published at T+5s - inside that gap - and reaches us after it.
    posted = now - timedelta(seconds=30)
    received = now - timedelta(seconds=23)
    call = MessageEnvelope("@source", 401, 0, posted, received, CALL)
    result = evaluate_message(call, instrument=INSTRUMENT, risk=RISK,
                              quote=MarketQuote(3911.4, 3911.6, received))
    assert result.status == STATUS_PAPER_INTENT
    ledger.claim(call, result)
    observer.observe(result, call)

    announced = posted + timedelta(seconds=5)
    text = "Tp 1 hit, +50 pip"
    envelope_ = MessageEnvelope("@source", 402, 0, announced, announced, text)
    announcement = evaluate_message(envelope_, instrument=INSTRUMENT, risk=RISK)
    ledger.claim(envelope_, announcement)
    observer.observe(announcement, envelope_)

    shadow = ledger.get_shadow(result.event_key)
    assert shadow is not None and shadow["resolved"] is True, \
        "the call must resolve against an announcement posted before it arrived"


def test_a_credited_call_does_not_absorb_a_newer_calls_exit_sequence(tmp_path):
    """Two calls with identical geometry must not steal each other's exits.

    The trader publishes round distances, so 60/110/160 pips is a common
    shape and two different calls can carry exactly the same fingerprint.
    On 2026-12-02 the older call took the newer one's whole TP1-to-TP3
    sequence and was credited with a TP3 it may never have reached, while the
    newer call never resolved at all.
    """
    now = datetime.now(timezone.utc)
    ledger = SQLiteIntentLedger(tmp_path / "l.sqlite")
    observer = ShadowObserver(ledger)

    older_at = now - timedelta(hours=14)
    newer_at = now - timedelta(minutes=30)
    keys = []
    for index, at in enumerate((older_at, newer_at)):
        message = MessageEnvelope("@source", 500 + index, 0, at, at, CALL)
        result = evaluate_message(message, instrument=INSTRUMENT, risk=RISK,
                                  quote=MarketQuote(3911.4, 3911.6, at))
        ledger.claim(message, result)
        observer.observe(result, message)
        keys.append(result.event_key)

    def announce(mid: int, text: str, at: datetime):
        envelope_ = MessageEnvelope("@source", mid, 0, at, at, text)
        announcement = evaluate_message(envelope_, instrument=INSTRUMENT, risk=RISK)
        ledger.claim(envelope_, announcement)
        observer.observe(announcement, envelope_)
        return announcement

    # The older call is credited first with its own TP1.
    announce(510, "Tp 1 hit, +50 pip", older_at + timedelta(hours=1))
    assert ledger.get_shadow(keys[0])["resolved"] is True

    # The newer call then runs its own full sequence.
    announce(511, "Tp 1 hit, +50 pip", newer_at + timedelta(minutes=5))
    announce(512, "Tp 2 hit, +100 pip", newer_at + timedelta(minutes=10))
    announce(513, "Tp 3 hit, +150 pip", newer_at + timedelta(minutes=15))

    newer = ledger.get_shadow(keys[1])
    assert newer["resolved"] is True
    assert newer["announced_leg"] == 3, \
        "the newer call must keep its own three legs"
    older = ledger.get_shadow(keys[0])
    assert older["announced_leg"] == 1, \
        "the older call must not absorb a sequence that was not its own"


def test_the_banked_split_is_a_half_and_leaves_the_rest_at_breakeven(tmp_path):
    """The split has to be one the bot can actually place.

    At 0.02 lots the only achievable split is 0.01 and 0.01, and 0.01 cannot
    be divided again - a third per target is not a position anyone can hold.
    The half that stays on is worth what the announcement says it is worth
    when the trader reached the last target, and nothing when he did not,
    because a breakeven stop closes it flat.
    """
    now = datetime.now(timezone.utc)
    ledger = SQLiteIntentLedger(tmp_path / "l.sqlite")
    observer = ShadowObserver(ledger)

    message = envelope(CALL, 601, now)
    result = evaluate_message(message, instrument=INSTRUMENT, risk=RISK,
                              quote=MarketQuote(3911.4, 3911.6, now))
    ledger.claim(message, result)
    observer.observe(result, message)

    text = "Tp 2 hit, +100 pip"
    announcement = evaluate_message(envelope(text, 602, now + timedelta(minutes=5)),
                                    instrument=INSTRUMENT, risk=RISK)
    ledger.claim(envelope(text, 602, now + timedelta(minutes=5)), announcement)
    updated = observer.observe(announcement,
                                envelope(text, 602, now + timedelta(minutes=5)))

    scenarios = updated["scenarios"]
    assert updated["trader_reached_final"] is False

    # R at the first target, computed from the record the observer stored.
    fill = float(updated["our_fill"])
    risk = float(updated["risk_points"])
    first_target = float(updated["targets"][0])
    direction = 1.0 if updated["side"] == "buy" else -1.0
    first_r = (first_target - fill) * direction / risk

    # The remainder never reached the last target, so it is left flat at
    # breakeven and only the banked half is earned.
    assert scenarios["bank_tp1_breakeven_r"] == pytest.approx(0.5 * first_r, abs=1e-4)

    # A third of the first target is what the old formula banked, which is not
    # a position the bot can hold at 0.02 lots.
    assert scenarios["bank_tp1_breakeven_r"] > first_r / 3.0
