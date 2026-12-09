"""Tests for the pre-trade risk controls.

Two things are being proved here, and they are different:

* the arithmetic of each guard, as pure functions, so a limit that is off by
  a factor of two cannot hide behind a test that only checks "blocked";
* that the engine actually consults them at the two places that matter — before
  an entry, and before every management pass — including the cases where the
  inputs cannot be read at all, because a guard that fails open is worse than
  no guard.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from rade.execution.engine import STATE_BLOCKED, ManagedTrade, trade_id_for
from rade.execution.guards import (
    GuardError,
    RiskLimits,
    RiskSnapshot,
    RiskState,
    adverse_drift,
    daily_loss_floor,
    evaluate,
    utc_day,
)

from tests.test_execution import (  # noqa: F401 - fixtures live with the engine tests
    FakeBroker,
    engine_for,
    envelope,
    evaluated,
)


def snapshot(**overrides) -> RiskSnapshot:
    base = dict(equity=10_000.0, day_start_equity=10_000.0, peak_equity=10_000.0,
                open_positions=0, spread=0.2, slippage=0.5)
    base.update(overrides)
    return RiskSnapshot(**base)


def sell(entry: float, *, stop: float | None = None,
         targets: list[float] | None = None) -> str:
    """A distinct SELL call, so the duplicate guard is not what is being tested."""
    stop = stop if stop is not None else round(entry + 10, 2)
    targets = targets or [round(entry - 5, 2), round(entry - 10, 2),
                          round(entry - 15, 2)]
    lines = [f"XAUUSD SELL NOW {entry:.2f}", f"Sl : {stop:.2f}"]
    lines.extend(f"Tp : {t:.2f}" for t in targets)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# the guards as arithmetic
# ---------------------------------------------------------------------------


def test_a_clean_account_passes_every_check():
    verdict = evaluate(RiskLimits(), snapshot())
    assert verdict.allowed is True
    reported = {check["check"] for check in verdict.checks}
    assert reported >= {
        "pause", "equity", "max_drawdown", "daily_loss",
        "max_open_positions", "max_spread",
    }


def test_a_disabled_control_is_not_reported_as_a_passed_check():
    # A check that is switched off has not been evaluated, so claiming it
    # passed would be a lie the log then repeats every trade.
    limits = RiskLimits()
    assert limits.max_slippage == 0.0
    reported = {check["check"] for check in evaluate(limits, snapshot()).checks}
    assert "max_slippage" not in reported
    assert "max_slippage" in limits.describe()["disabled"]

    # Switch it back on and it reappears, so the absence above is the setting
    # and not a check that was quietly deleted.
    rearmed = {check["check"] for check in
               evaluate(RiskLimits(max_slippage=3.0), snapshot()).checks}
    assert "max_slippage" in rearmed


def test_the_daily_loss_breaker_blocks_at_the_limit_and_names_the_floor():
    limits = RiskLimits(daily_loss_fraction=0.02)
    # 2% of 10,000 is 200, so 9,800 is the floor. Exactly at it is blocked:
    # the limit is a ceiling on loss, not a target to reach.
    assert evaluate(limits, snapshot(equity=9_801.0)).allowed is True
    verdict = evaluate(limits, snapshot(equity=9_800.0))
    assert verdict.allowed is False
    assert "day's loss" in verdict.reason
    assert "9800" in verdict.reason


def test_the_drawdown_stop_uses_the_peak_not_the_day():
    limits = RiskLimits(max_drawdown_fraction=0.05, daily_loss_fraction=0.0)
    # The peak was 12,000, so the floor is 11,400 even though the day opened
    # at 11,900 and the daily breaker would allow trading.
    verdict = evaluate(limits, snapshot(equity=11_300.0, peak_equity=12_000.0,
                                        day_start_equity=11_900.0))
    assert verdict.allowed is False
    assert "drawdown floor" in verdict.reason


def test_the_open_position_limit_counts_before_it_places():
    limits = RiskLimits(max_open_positions=2)
    assert evaluate(limits, snapshot(open_positions=1)).allowed is True
    verdict = evaluate(limits, snapshot(open_positions=2))
    assert verdict.allowed is False
    assert "limit is 2" in verdict.reason


def test_a_wide_spread_blocks_before_the_price_is_used():
    limits = RiskLimits(max_spread=1.0)
    assert evaluate(limits, snapshot(spread=1.0)).allowed is True
    verdict = evaluate(limits, snapshot(spread=1.5))
    assert verdict.allowed is False
    assert "spread" in verdict.reason


def test_slippage_is_measured_from_the_published_entry():
    limits = RiskLimits(max_slippage=3.0)
    assert evaluate(limits, snapshot(slippage=3.0)).allowed is True
    verdict = evaluate(limits, snapshot(slippage=3.1))
    assert verdict.allowed is False
    assert "published entry" in verdict.reason


def test_the_drawdown_stop_is_reported_before_the_daily_breaker():
    """The more serious reason is the one recorded."""
    limits = RiskLimits(daily_loss_fraction=0.01, max_drawdown_fraction=0.02)
    verdict = evaluate(limits, snapshot(equity=9_000.0))
    assert verdict.allowed is False
    assert "drawdown floor" in verdict.reason


def test_an_unreadable_pause_switch_blocks_everything():
    verdict = evaluate(RiskLimits(), snapshot(paused=None))
    assert verdict.allowed is False
    assert "could not be read" in verdict.reason


def test_a_paused_account_blocks_and_says_why():
    verdict = evaluate(RiskLimits(), snapshot(paused=True,
                                              pause_reason="manual intervention"))
    assert verdict.allowed is False
    assert "manual intervention" in verdict.reason


def test_unusable_equity_blocks_because_no_size_can_be_computed():
    verdict = evaluate(RiskLimits(), snapshot(equity=0.0))
    assert verdict.allowed is False
    assert "equity is not usable" in verdict.reason


def test_a_disabled_check_is_reported_as_disabled_not_as_passing():
    described = RiskLimits(max_spread=0.0, max_slippage=0.0).describe()
    assert set(described["disabled"]) == {"max_spread", "max_slippage"}
    assert described["max_open_positions"] == 1


def test_limits_come_from_the_environment_and_reject_nonsense():
    limits = RiskLimits.from_env({"MIRROR_MAX_OPEN_POSITIONS": "1",
                                  "MIRROR_DAILY_LOSS_FRACTION": "0.01"})
    assert limits.max_open_positions == 1
    assert limits.daily_loss_fraction == pytest.approx(0.01)
    with pytest.raises(GuardError):
        RiskLimits.from_env({"MIRROR_MAX_SPREAD": "wide"})
    with pytest.raises(GuardError):
        RiskLimits.from_env({"MIRROR_MAX_OPEN_POSITIONS": "-1"})


def test_an_unset_limit_falls_back_to_the_tight_value_not_a_permissive_one():
    """A missing environment variable must not silently widen a limit.

    The defaults are the measured values, so a deployment that forgets to set
    ``MIRROR_MAX_SPREAD`` gets a 1.0 tripwire rather than a 5.0 hole.

    Slippage is the one control that is off by default, and it has to say so:
    ``describe()["disabled"]`` names it rather than letting a switched-off
    control read as a passing one.
    """
    limits = RiskLimits.from_env({})
    assert limits.max_open_positions == 1
    assert limits.daily_loss_fraction == pytest.approx(0.01)
    assert limits.max_drawdown_fraction == pytest.approx(0.0335)
    assert limits.max_spread == pytest.approx(1.0)
    assert limits.max_slippage == pytest.approx(0.0)
    assert limits.describe()["disabled"] == ["max_slippage"]


def test_slippage_can_be_switched_back_on_without_a_code_change():
    """Off by default is not removed: the path is intact and configurable."""
    limits = RiskLimits.from_env({"MIRROR_MAX_SLIPPAGE": "3.0"})
    assert limits.max_slippage == pytest.approx(3.0)
    assert limits.describe()["disabled"] == []


# ---------------------------------------------------------------------------
# the state that has to survive a restart
# ---------------------------------------------------------------------------


def test_the_day_rolls_over_at_utc_midnight_and_keeps_the_peak():
    state = RiskState(day="2026-11-12", day_start_equity=10_000.0,
                      peak_equity=10_500.0)
    rolled = state.rolled(9_900.0, now=datetime(2026, 11, 13, 0, 0,
                                                tzinfo=timezone.utc))
    assert rolled.day == "2026-11-13"
    assert rolled.day_start_equity == pytest.approx(9_900.0), "a new day opens here"
    assert rolled.peak_equity == pytest.approx(10_500.0), "the peak is history"


def test_within_a_day_the_opening_equity_is_kept():
    state = RiskState(day=utc_day(), day_start_equity=10_000.0, peak_equity=10_000.0)
    rolled = state.rolled(10_400.0)
    assert rolled.day_start_equity == pytest.approx(10_000.0)
    assert rolled.peak_equity == pytest.approx(10_400.0)


# ---------------------------------------------------------------------------
# the engine actually consults them
# ---------------------------------------------------------------------------


def test_a_breaker_trips_before_the_order_is_sent(tmp_path):
    broker = FakeBroker()
    engine, ledger, _ = engine_for(tmp_path, broker)
    engine.limits = RiskLimits(daily_loss_fraction=0.02)

    # The first trade opens the day at 10,000.
    first = evaluated(sell(3915), mid=100)
    engine.execute(first, envelope(sell(3915), mid=100))
    assert broker.place_calls, "the first order should go out"

    # The account drops past the 2% floor, then a second, different signal
    # arrives.
    broker.account_equity = 9_700.0
    second = evaluated(sell(3916), mid=101)
    outcome = engine.execute(second, envelope(sell(3916), mid=101))

    assert outcome.get("executed") is False
    assert outcome.get("guard") is True
    assert len(broker.place_calls) == 1, "no second order was sent"
    trade = ManagedTrade.from_row(ledger.get_trade(trade_id_for(second.event_key)))
    assert trade.state == STATE_BLOCKED
    assert "day's loss" in trade.note


def test_the_equity_is_re_read_for_every_order(tmp_path):
    """A process up for days must not size against its startup balance.

    Sizing happens in the pipeline, so the refresh lives in ``RiskConfig``:
    the provider is called per signal, and a provider that cannot answer
    blocks the signal rather than falling back to the startup number.
    """
    from rade.observer.mirror_pipeline import (
        InstrumentSpec,
        MarketQuote,
        MessageEnvelope,
        RiskConfig,
        evaluate_message,
    )

    instrument = InstrumentSpec("XAUUSD", 100, 0.01, 0.01, 50, units_confirmed=True)
    balance = {"equity": 10_000.0}
    risk = RiskConfig(10_000.0, 0.005, 2.0,
                      equity_provider=lambda: balance["equity"])

    def size(mid: int) -> float:
        message = MessageEnvelope("@source", mid, 0, datetime(2026, 11, 13, 12, 0,
                                                             tzinfo=timezone.utc),
                                  datetime(2026, 11, 13, 12, 0, tzinfo=timezone.utc),
                                  "XAUUSD SELL NOW 3915\nSl : 3925\nTp : 3910")
        result = evaluate_message(message, instrument=instrument, risk=risk,
                                  quote=MarketQuote(3915.0, 3915.0,
                                                    datetime(2026, 11, 13, 12, 0,
                                                             tzinfo=timezone.utc)))
        assert result.status == "paper_intent", result.reason
        return float(result.order_intent["size_lots"])

    small = size(200)
    balance["equity"] = 20_000.0
    large = size(201)
    assert large == pytest.approx(small * 2, rel=0.02)


def test_a_failing_equity_provider_blocks_instead_of_using_the_startup_number():
    from rade.observer.mirror_pipeline import (
        InstrumentSpec,
        MarketQuote,
        MessageEnvelope,
        RiskConfig,
        evaluate_message,
    )

    def broken() -> float:
        raise RuntimeError("the account state is unavailable")

    message = MessageEnvelope("@source", 202, 0,
                              datetime(2026, 11, 13, 12, 0, tzinfo=timezone.utc),
                              datetime(2026, 11, 13, 12, 0, tzinfo=timezone.utc),
                              "XAUUSD SELL NOW 3915\nSl : 3925\nTp : 3910")
    result = evaluate_message(
        message,
        instrument=InstrumentSpec("XAUUSD", 100, 0.01, 0.01, 50, units_confirmed=True),
        risk=RiskConfig(10_000.0, 0.005, 2.0, equity_provider=broken),
        quote=MarketQuote(3915.0, 3915.0,
                          datetime(2026, 11, 13, 12, 0, tzinfo=timezone.utc)),
    )
    assert result.status == "blocked"
    assert "could not be read at sizing time" in result.reason


def test_the_open_position_limit_stops_the_next_signal(tmp_path):
    broker = FakeBroker()
    engine, ledger, _ = engine_for(tmp_path, broker)
    engine.limits = RiskLimits(max_open_positions=1)

    first = evaluated(sell(3915), mid=300)
    engine.execute(first, envelope(sell(3915), mid=300))
    assert broker.place_calls, "the first order fits"

    second = evaluated(sell(3917), mid=301)
    outcome = engine.execute(second, envelope(sell(3917), mid=301))
    assert outcome.get("guard") is True
    assert "already open" in outcome["reason"]
    assert len(broker.place_calls) == 1


def test_an_unreadable_equity_blocks_the_order(tmp_path):
    broker = FakeBroker()
    engine, ledger, _ = engine_for(tmp_path, broker)
    broker.fail_equity = True

    result = evaluated(mid=400)
    outcome = engine.execute(result, envelope(mid=400))

    assert outcome.get("guard") is True
    assert "equity could not be read" in outcome["reason"]
    assert broker.place_calls == []
    trade = ManagedTrade.from_row(ledger.get_trade(trade_id_for(result.event_key)))
    assert trade.state == STATE_BLOCKED


def test_a_wide_spread_blocks_the_order(tmp_path):
    broker = FakeBroker(bid=3915.0, ask=3918.0)   # 3.0 wide
    engine, ledger, _ = engine_for(tmp_path, broker)
    engine.limits = RiskLimits(max_spread=1.0, max_slippage=100.0)

    result = evaluated(mid=500)
    outcome = engine.execute(result, envelope(mid=500))
    assert outcome.get("guard") is True
    assert "spread" in outcome["reason"]
    assert broker.place_calls == []


def test_a_pause_stops_new_orders(tmp_path):
    broker = FakeBroker()
    engine, ledger, _ = engine_for(tmp_path, broker)
    engine.pause(reason="operator stepped away", changed_by="test")

    result = evaluated(mid=600)
    outcome = engine.execute(result, envelope(mid=600))
    assert outcome.get("guard") is True
    assert "paused" in outcome["reason"]
    assert broker.place_calls == []


def test_a_pause_stops_management_but_leaves_the_broker_stop_attached(tmp_path):
    broker = FakeBroker()
    engine, ledger, _ = engine_for(tmp_path, broker)
    result = evaluated(mid=700)
    engine.execute(result, envelope(mid=700))
    trade_id = trade_id_for(result.event_key)
    engine.confirm_fill(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    engine.pause(reason="manual", changed_by="test")
    broker.bid, broker.ask = 3909.8, 3910.0
    outcome = engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    assert outcome.get("paused") is True
    assert broker.close_calls == [], "no leg ran while paused"
    assert broker.modify_calls == [], "no stop moved while paused"
    # The position still carries the stop that was attached at entry.
    position = broker.position_book[0]
    assert engine._attached_levels(position).stop == pytest.approx(3925.0)


def test_the_pause_switch_is_a_row_that_survives_a_new_engine(tmp_path):
    """The switch is the stored row, not a flag in the process."""
    broker = FakeBroker()
    engine, ledger, _ = engine_for(tmp_path, broker)
    engine.pause(reason="storage test", changed_by="test")

    # A new engine over the same ledger is what a restart produces.
    from rade.execution.engine import ExecutionEngine
    restarted = ExecutionEngine(broker=FakeBroker(), ledger=ledger,
                                log=lambda line: None,
                                fixed_lots=0.03, max_trade_risk_usd=50.0)
    state = restarted.pause_state()
    assert state["paused"] is True
    assert state["reason"] == "storage test"

    restarted.resume(reason="clear", changed_by="test")
    assert restarted.pause_state()["paused"] is False


def test_the_guard_state_reports_what_is_enforced(tmp_path):
    broker = FakeBroker()
    engine, ledger, _ = engine_for(tmp_path, broker)
    engine.limits = RiskLimits(max_spread=0.0)
    described = engine.guard_state()
    # Slippage ships switched off, so a guard state that named only the control
    # this test disabled would be hiding one that is off in production.
    assert described["limits"]["disabled"] == ["max_spread", "max_slippage"]
    assert described["limits"]["max_open_positions"] == 1
    # The entry floor is a rule the operator has to be able to read back from
    # the running process, not one they have to infer from the environment.
    # 0.4 is the break-even of the trailing policy's outcome distribution.
    assert described["entry_floor_r"] == pytest.approx(0.4)


# ---------------------------------------------------------------------------
# the same call posted twice
# ---------------------------------------------------------------------------

#: Taken verbatim from the channel: messages 18788 and 18789 carry identical
#: text and identical timestamps, because the channel re-posts its calls. The
#: event key includes the message id, so the store's unique constraint cannot
#: see that these are one idea.
DOUBLE_POST = "XAUUSD BUY NOW 3909\ufe0f\nSl : 3900\nTp : 3915\nTp : 3920\nTp : 3925"


def test_the_same_call_posted_twice_is_copied_once(tmp_path):
    # The quote is placed where this signal was published, so the slippage
    # guard passes and this test is about duplication only.
    broker = FakeBroker(bid=3909.0, ask=3909.2)
    engine, ledger, _ = engine_for(tmp_path, broker)
    quote = (3909.0, 3909.2)
    first = evaluated(DOUBLE_POST, mid=880, quote=quote)
    engine.execute(first, envelope(DOUBLE_POST, mid=880))
    assert len(broker.place_calls) == 1

    # The channel posts the identical call again under a new message id.
    second = evaluated(DOUBLE_POST, mid=889, quote=quote)
    outcome = engine.execute(second, envelope(DOUBLE_POST, mid=889))

    assert outcome.get("executed") is False
    assert len(broker.place_calls) == 1, "the second post must not place an order"
    trade = ManagedTrade.from_row(ledger.get_trade(trade_id_for(second.event_key)))
    assert trade.state == "not_copied"
    assert "posted again" in trade.note


def test_a_different_call_is_still_copied(tmp_path):
    """The duplicate check is about identical text, not about frequency.

    The position limit is raised here so the test is about the duplicate rule:
    with the production limit of one, a second call is correctly refused.
    """
    broker = FakeBroker()
    engine, ledger, _ = engine_for(tmp_path, broker)
    engine.limits = RiskLimits(max_open_positions=2, max_slippage=10.0)
    engine.execute(evaluated(sell(3915), mid=890), envelope(sell(3915), mid=890))
    other = sell(3918)
    outcome = engine.execute(evaluated(other, mid=891), envelope(other, mid=891))
    assert outcome.get("executed") is True
    assert len(broker.place_calls) == 2


def test_a_failed_duplicate_lookup_blocks_rather_than_guesses(tmp_path):
    broker = FakeBroker()
    engine, ledger, _ = engine_for(tmp_path, broker)

    def explode(*args, **kwargs):
        raise RuntimeError("the store is unavailable")

    ledger.same_text_recently = explode
    outcome = engine.execute(evaluated(mid=892), envelope(mid=892))
    assert outcome.get("executed") is False
    assert broker.place_calls == []


# ---------------------------------------------------------------------------
# the startup read: a misconfigured deploy should say so before a signal
# ---------------------------------------------------------------------------


def test_the_startup_read_reports_what_the_guards_can_see(tmp_path):
    engine, ledger, broker = engine_for(tmp_path, FakeBroker())
    ledger.set_paused(paused=True, reason="reviewing by hand", changed_by="test")

    report = engine.guard_preflight()

    assert report["readable"] is True
    assert report["problems"] == []
    assert report["equity"] == pytest.approx(broker.account_equity)
    # Never written: the switch is read, not reset.
    assert report["control"]["paused"] is True
    assert report["control"]["reason"] == "reviewing by hand"
    # Slippage ships switched off, so the report names it rather than implying
    # every control is armed.
    assert report["limits"]["disabled"] == ["max_slippage"]
    # The dashboard reads the same report through guard_state.
    assert engine.guard_state()["preflight"] is report


def test_the_startup_read_reports_an_unreadable_risk_table(tmp_path):
    """A missing migration must not look like a healthy copier."""
    engine, ledger, broker = engine_for(tmp_path, FakeBroker())

    def missing(*args, **kwargs):
        raise RuntimeError('no such table: mirror_risk_state')

    ledger.risk_state = missing
    report = engine.guard_preflight()

    assert report["readable"] is False
    assert any("mirror_risk_state" in problem for problem in report["problems"])
    # The rest is still read, so one bad table does not hide the others.
    assert report["control"] is None
    assert report["equity"] == pytest.approx(broker.account_equity)


def test_the_startup_read_reports_unreadable_equity(tmp_path):
    broker = FakeBroker()
    broker.fail_equity = True
    engine, _, _ = engine_for(tmp_path, broker)

    report = engine.guard_preflight()

    assert report["readable"] is False
    assert any("equity" in problem for problem in report["problems"])


# ---------------------------------------------------------------------------
# slippage, measured as movement against us
# ---------------------------------------------------------------------------
#
# The incident: on 2026-12-07 RADE-2dfcba89 filled at 3765.27 against a
# published entry of 3756. The call was a 4-point stop and $8.00 of risk; the
# fill made it 13.27 points and $26.42, and it stopped out for -$26.92.
#
# The guard was off, so nothing looked at that 9.21-point drift. Switching it
# back on as it stood would not have helped either: it measured the *absolute*
# distance from the published entry, and this channel's good fills land 5-7
# points better than that. It would have refused the winning trades and, at a
# loose enough setting, waved this one through.


@pytest.mark.parametrize("side, entry, reference, expected", [
    # A buy filled below the published entry is better than published: no risk.
    ("buy", 3756.0, 3750.0, 0.0),
    ("buy", 3756.0, 3756.0, 0.0),
    # A buy filled above it has paid more, so the stop is further away.
    ("buy", 3756.0, 3765.27, pytest.approx(9.27)),
    # The mirror image for a sell.
    ("sell", 3790.0, 3797.0, 0.0),
    ("sell", 3790.0, 3790.0, 0.0),
    ("sell", 3790.0, 3784.83, pytest.approx(5.17)),
])
def test_slippage_counts_only_movement_against_us(side, entry, reference, expected):
    assert adverse_drift(side, entry, reference) == expected


def test_a_fill_better_than_published_is_not_slippage_however_far():
    """A fill on the favourable side must never count, at any distance.

    The old absolute measure could not tell these apart from the bad ones, which
    is why rearming it as it stood would have refused the good trades.
    """
    # A sell is better when it sells higher than published.
    assert adverse_drift("sell", 3790.0, 3803.0) == 0.0
    # A buy is better when it buys lower than published.
    assert adverse_drift("buy", 3756.0, 3743.0) == 0.0


def test_a_fill_on_the_wrong_side_is_adverse_however_small():
    # Selling below the published entry is selling for less.
    assert adverse_drift("sell", 3790.0, 3783.0) == pytest.approx(7.0)
    assert adverse_drift("buy", 3756.0, 3765.27) == pytest.approx(9.27)


def test_an_unknown_entry_cannot_produce_slippage():
    # Fail closed would be wrong here: with no published entry there is nothing
    # to drift from, and inventing a number would block every such trade.
    assert adverse_drift("buy", 0.0, 3765.0) == 0.0


def test_the_december_fill_is_refused_on_the_ratio():
    """The exact numbers from RADE-2dfcba89.

    9.27 points of drift on a 4-point stop is 2.32 of the stop: entering there
    risked 26.42 on a call sized for 8.00.
    """
    limits = RiskLimits(max_slippage_r=1.0)
    drift = adverse_drift("buy", 3756.0, 3765.27)
    verdict = evaluate(limits, snapshot(slippage=drift, stop_distance=4.0))
    assert verdict.allowed is False
    assert "2.32 of the entire 4 stop" in verdict.reason
    assert "several times what the call was sized for" in verdict.reason


def test_the_same_drift_is_fine_on_a_wide_stop():
    """The ratio is the point: 9.27 is fatal on a 4-point stop, ordinary on 20."""
    limits = RiskLimits(max_slippage_r=1.0)
    verdict = evaluate(limits, snapshot(slippage=9.27, stop_distance=20.0))
    assert verdict.allowed is True


def test_the_ledger_ratio_separates_the_bad_fill_from_the_rest():
    """Every fill on record, against a 1.0 limit.

    Measured from the live ledger on 2026-12-08: 13 fills, adverse drift
    0.20-9.44, ratio 0.02-2.32. Exactly one exceeds 1.0 twice over, and one
    other exceeds it - the two where the market had run furthest before the
    order went out.
    """
    limits = RiskLimits(max_slippage_r=1.0)
    ratios = [0.11, 0.94, 0.61, 1.16, 0.17, 0.46, 0.24, 0.79, 0.79, 0.73,
              0.52, 2.32, 0.02]
    blocked = [r for r in ratios
               if not evaluate(limits, snapshot(slippage=r, stop_distance=1.0)).allowed]
    assert blocked == [1.16, 2.32]


def test_a_fill_inside_the_ratio_still_trades():
    limits = RiskLimits(max_slippage_r=1.0)
    verdict = evaluate(limits, snapshot(slippage=1.5, stop_distance=2.0))
    assert verdict.allowed is True


# ---------------------------------------------------------------------------
# the daily breaker: a dollar ceiling alongside the fraction
# ---------------------------------------------------------------------------


def test_a_dollar_ceiling_beats_the_fraction_on_a_large_account():
    """1% of 100,000 is 1,000, which is not what "stop risking it" means."""
    limits = RiskLimits(daily_loss_fraction=0.01, max_daily_loss_usd=150.0)
    floor, how = daily_loss_floor(limits, 100_000.0)
    assert floor == pytest.approx(99_850.0)
    assert "150" in how


def test_the_tighter_rule_always_wins():
    """Adding a second rule may only tighten the breaker, never loosen it.

    A huge dollar ceiling must not override a tight fraction, and a loose
    fraction must not override a tight ceiling.
    """
    loose_dollars = RiskLimits(daily_loss_fraction=0.01, max_daily_loss_usd=5_000.0)
    assert daily_loss_floor(loose_dollars, 100_000.0)[0] == pytest.approx(99_000.0)

    tight_dollars = RiskLimits(daily_loss_fraction=0.20, max_daily_loss_usd=150.0)
    assert daily_loss_floor(tight_dollars, 100_000.0)[0] == pytest.approx(99_850.0)


def test_the_fraction_still_works_when_no_ceiling_is_set():
    limits = RiskLimits(daily_loss_fraction=0.01)
    assert daily_loss_floor(limits, 10_000.0)[0] == pytest.approx(9_900.0)


def test_a_ceiling_works_alone():
    limits = RiskLimits(daily_loss_fraction=0.0, max_daily_loss_usd=150.0)
    assert daily_loss_floor(limits, 10_000.0)[0] == pytest.approx(9_850.0)


def test_neither_rule_configured_reports_no_floor():
    assert daily_loss_floor(RiskLimits(daily_loss_fraction=0.0), 10_000.0) is None


def test_the_dollar_ceiling_blocks_at_its_floor():
    limits = RiskLimits(daily_loss_fraction=0.01, max_daily_loss_usd=150.0)
    # Day opened at 100,000: the ceiling puts the floor at 99,850.
    assert evaluate(limits, snapshot(equity=99_851.0,
                                     day_start_equity=100_000.0)).allowed is True
    verdict = evaluate(limits, snapshot(equity=99_850.0,
                                        day_start_equity=100_000.0))
    assert verdict.allowed is False
    assert "99,850" in verdict.reason.replace(",", "") or "99850" in verdict.reason


def test_the_status_room_uses_the_same_floor_as_the_guard(tmp_path):
    """The dashboard must not report a floor the order is not refused on."""
    engine, _, _ = engine_for(tmp_path)
    engine.limits = RiskLimits(daily_loss_fraction=0.01, max_daily_loss_usd=150.0)

    room = engine._risk_room(100_000.0)
    guard = daily_loss_floor(engine.limits, 100_000.0)[0]

    assert room["daily_floor"] == pytest.approx(guard, abs=0.01)
