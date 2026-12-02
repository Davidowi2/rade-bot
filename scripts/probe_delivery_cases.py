"""Drive the Gate 3 cases that depend on delivery rather than one evaluation.

`probe_intake_cases.py` covers the cases that can be decided from a single
message: the instruction, the quote, and the size. The rest of the matrix in
`docs/22` §Gate 3 cannot be decided that way, because what they test is what
happens *across* messages and across a process boundary:

    duplicate text, new message id · reconnect gap · broker-rejected order ·
    stop move after TP1 · TP3 closure · restart mid-trade ·
    unreadable position read · orphaned position

Every case here runs through the real `ExecutionEngine` and the real
`process_once`, against the in-memory broker double the engine tests use.
Nothing is sent anywhere: there is no gateway in this process and no network
call. The point is to exercise the engine's own decisions, not to imitate a
broker.

The double is imported from the test suite on purpose. Two copies of a broker
fake drift, and a probe that measures a fake the tests no longer use proves
only that the copy works.

    python scripts/probe_delivery_cases.py
    python scripts/probe_delivery_cases.py --keep
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from rade.execution.engine import (
    STATE_CLOSED,
    STATE_NOT_COPIED,
    STATE_OPEN,
    STATE_PARTIAL,
    STATE_REJECTED,
    ExecutionEngine,
    ManagedTrade,
    trade_id_for,
)
from rade.observer.mirror_pipeline import (
    STATUS_DUPLICATE,
    STATUS_PAPER_INTENT,
    SQLiteIntentLedger,
    process_once,
)

# The same double, the same sample signal and the same sizing the engine tests
# use, so a case that passes here cannot be passing because of a different fake.
from tests.test_execution import (  # noqa: E402
    FIXED_LOTS,
    INSTRUMENT,
    MAX_RISK_USD,
    NOW,
    ONE_TARGET,
    RISK,
    THREE_TARGETS,
    TWO_TARGETS,
    FakeBroker,
    envelope,
    evaluated,
)
from rade.observer.mirror_pipeline import MarketQuote  # noqa: E402


def _engine(broker: FakeBroker, db: Path, **kwargs) -> ExecutionEngine:
    """One engine over one ledger. A second call is a restart."""
    return ExecutionEngine(
        broker=broker,
        ledger=SQLiteIntentLedger(db),
        notifier=None,
        log=lambda line: None,
        fixed_lots=FIXED_LOTS,
        max_trade_risk_usd=MAX_RISK_USD,
        duplicate_window_s=kwargs.pop("duplicate_window_s", 900),
        **kwargs,
    )


def _open(engine: ExecutionEngine, result, message) -> ManagedTrade:
    """Execute a signal and confirm its fill, as the listener does."""
    engine.execute(result, message)
    trade = ManagedTrade.from_row(
        engine.ledger.get_trade(trade_id_for(result.event_key)))
    if trade is not None:
        engine.confirm_fill(trade)
    return ManagedTrade.from_row(
        engine.ledger.get_trade(trade_id_for(result.event_key)))


# ---------------------------------------------------------------------------
# the cases
# ---------------------------------------------------------------------------

def case_duplicate_text(db: Path) -> dict:
    """The channel posts one call twice, with two message ids."""
    broker = FakeBroker()
    engine = _engine(broker, db)
    first = evaluated(mid=100)
    second = evaluated(mid=101)          # same text, different id, new event key

    engine.execute(first, envelope(mid=100))
    outcome = engine.execute(second, envelope(mid=101))

    trade = ManagedTrade.from_row(
        engine.ledger.get_trade(trade_id_for(second.event_key)))
    problems = []
    if len(broker.place_calls) != 1:
        problems.append(f"the broker saw {len(broker.place_calls)} orders, expected 1")
    if trade is None or trade.state != STATE_NOT_COPIED:
        problems.append(f"second message state is {getattr(trade, 'state', None)!r}, "
                        f"expected {STATE_NOT_COPIED!r}")
    return {
        "case": "duplicate text with a new message id",
        "expected": f"one order, second message {STATE_NOT_COPIED}",
        "observed": {"orders": len(broker.place_calls),
                     "second_state": getattr(trade, "state", None),
                     "reason": (outcome or {}).get("reason")},
        "problems": problems,
    }


def case_reconnect_gap(db: Path) -> dict:
    """A batch recovered after a gap: every message once, nothing twice.

    Three *different* calls, so the case measures the gap fill and not the
    duplicate-text guard, which is its own case.
    """
    broker = FakeBroker()
    ledger = SQLiteIntentLedger(db)
    texts = [THREE_TARGETS, TWO_TARGETS, ONE_TARGET]
    mids = [201, 202, 203]

    def pass_once() -> list[str]:
        seen = []
        for mid, text in zip(mids, texts):
            result = process_once(
                envelope(text, mid=mid), ledger=ledger, instrument=INSTRUMENT,
                risk=RISK, quote=MarketQuote(3915.0, 3915.0, NOW))
            seen.append(result.status)
        return seen

    first_pass = pass_once()
    second_pass = pass_once()          # the same gap filled again

    problems = []
    if any(status != STATUS_PAPER_INTENT for status in first_pass):
        problems.append(f"the first pass produced {first_pass}, expected three intents")
    if any(status != STATUS_DUPLICATE for status in second_pass):
        problems.append(f"the replayed batch produced {second_pass}, expected all duplicate")
    return {
        "case": "reconnect gap replayed",
        "expected": "three intents, then three duplicates",
        "observed": {"first_pass": first_pass, "second_pass": second_pass},
        "problems": problems,
    }


def case_broker_rejects(db: Path) -> dict:
    """The broker answers 'no'. The trade must say so and hold nothing."""
    broker = FakeBroker()
    broker.reject_place = True
    engine = _engine(broker, db)
    result = evaluated()

    engine.execute(result, envelope())
    trade = ManagedTrade.from_row(
        engine.ledger.get_trade(trade_id_for(result.event_key)))

    problems = []
    if trade is None or trade.state != STATE_REJECTED:
        problems.append(f"state is {getattr(trade, 'state', None)!r}, "
                        f"expected {STATE_REJECTED!r}")
    if len(broker.place_calls) != 1:
        problems.append(f"{len(broker.place_calls)} orders attempted, expected exactly 1")
    if broker.position_book:
        problems.append("a rejected order left a position behind")
    return {
        "case": "broker-rejected order",
        "expected": f"{STATE_REJECTED}, one attempt, no position",
        "observed": {"state": getattr(trade, "state", None),
                     "attempts": len(broker.place_calls),
                     "positions": len(broker.position_book)},
        "problems": problems,
    }


def case_stop_move_after_tp1(db: Path) -> dict:
    """Passing TP1 removes risk; it does not bank profit."""
    broker = FakeBroker()
    engine = _engine(broker, db)
    result = evaluated()
    trade = _open(engine, result, envelope())

    broker.bid, broker.ask = 3909.5, 3909.7      # the short reaches TP1 3910
    outcome = engine.manage_trade(
        ManagedTrade.from_row(engine.ledger.get_trade(trade.trade_id)))
    after = ManagedTrade.from_row(engine.ledger.get_trade(trade.trade_id))

    problems = []
    if not outcome.get("stop_moved"):
        problems.append(f"the stop did not move: {outcome}")
    if broker.close_calls:
        problems.append("a position was closed at TP1")
    if not broker.modify_calls:
        problems.append("no stop modification reached the broker")
    elif broker.modify_calls[0]["stop_loss"] != 3910.0:
        problems.append(f"the stop moved to {broker.modify_calls[0]['stop_loss']}, "
                        "expected 3910.0 (TP1)")
    if after.state != STATE_OPEN or after.legs_done != 1:
        problems.append(f"state {after.state!r} legs {after.legs_done}, "
                        "expected open / 1")
    return {
        "case": "stop move after TP1",
        "expected": "stop moves to TP1, nothing closed, still open",
        "observed": {"stop_moved": outcome.get("stop_moved"),
                     "closed_qty": outcome.get("closed_qty"),
                     "stop_now": after.current_stop,
                     "legs_done": after.legs_done},
        "problems": problems,
    }


def case_tp3_closure(db: Path) -> dict:
    """The final target is owned by the broker's attached TP, not raced by us.

    The order carries the final target as its take profit, so when price
    reaches it the broker closes the position. The manager records that it saw
    the level and waits instead of sending a second close - closing alongside
    an attached target is how a position gets closed twice. Only if the broker
    does not fill within the bounded window does the manager take over.
    """
    broker = FakeBroker()
    engine = _engine(broker, db)
    result = evaluated()
    trade = _open(engine, result, envelope())

    for bid, ask in ((3909.5, 3909.7), (3904.8, 3905.0)):
        broker.bid, broker.ask = bid, ask
        engine.manage_trade(ManagedTrade.from_row(
            engine.ledger.get_trade(trade.trade_id)))

    # Price reaches the final target (3900). The attached target owns this.
    broker.bid, broker.ask = 3899.8, 3900.0
    first = engine.manage_trade(ManagedTrade.from_row(
        engine.ledger.get_trade(trade.trade_id)))

    problems = []
    if not first.get("waiting"):
        problems.append(f"the manager did not wait for the attached target: {first}")
    if broker.close_calls:
        problems.append("the manager raced the attached take profit")

    # The broker never fills, so the bounded takeover closes it.
    outcome = first
    for _ in range(engine.max_target_waits):
        outcome = engine.manage_trade(ManagedTrade.from_row(
            engine.ledger.get_trade(trade.trade_id)))
    after = ManagedTrade.from_row(engine.ledger.get_trade(trade.trade_id))

    if not outcome.get("closed"):
        problems.append(f"the takeover did not close the remainder: {outcome}")
    if after.state not in {STATE_CLOSED, STATE_PARTIAL}:
        problems.append(f"state is {after.state!r}, expected closed or partial")
    if broker.position_book:
        problems.append("a position survived the final target")
    return {
        "case": "TP3 closure",
        "expected": "waits for the attached target, then takes over",
        "observed": {"waited": bool(first.get("waiting")),
                     "close_calls": len(broker.close_calls),
                     "state": after.state},
        "problems": problems,
    }


def case_restart_mid_trade(db: Path) -> dict:
    """A second process over the same store must adopt, not resubmit."""
    broker = FakeBroker()
    first = _engine(broker, db)
    result = evaluated()
    trade = _open(first, result, envelope())
    placed = len(broker.place_calls)

    restarted = _engine(broker, db)              # the process came back
    summary = restarted.reconcile()
    after = ManagedTrade.from_row(restarted.ledger.get_trade(trade.trade_id))

    problems = []
    if len(broker.place_calls) != placed:
        problems.append(f"the restart placed {len(broker.place_calls) - placed} "
                        "extra order(s)")
    if after is None or after.state != STATE_OPEN:
        problems.append(f"state after reconcile is {getattr(after, 'state', None)!r}, "
                        f"expected {STATE_OPEN!r}")
    if summary.get("open", 0) != 1:
        problems.append(f"reconcile reported {summary.get('open')} open, expected 1")
    return {
        "case": "restart mid-trade",
        "expected": "adopted, no second order, still open",
        "observed": {"orders_before": placed, "orders_after": len(broker.place_calls),
                     "reconcile": {k: summary.get(k) for k in ("considered", "open", "closed")}},
        "problems": problems,
    }


def case_unreadable_positions(db: Path) -> dict:
    """A failed read is not evidence of a closed position."""
    broker = FakeBroker()
    engine = _engine(broker, db)
    result = evaluated()
    trade = _open(engine, result, envelope())

    broker.fail_positions = True
    summary = engine.manage()
    after = ManagedTrade.from_row(engine.ledger.get_trade(trade.trade_id))

    problems = []
    if summary.get("closed", 0) != 0:
        problems.append("an unreadable position feed was read as 'closed'")
    if broker.close_calls:
        problems.append("a close was attempted without being able to read the position")
    if after.state != STATE_OPEN:
        problems.append(f"state is {after.state!r}, expected {STATE_OPEN!r}")
    return {
        "case": "unreadable position read",
        "expected": "no close, no write-off, still open",
        "observed": {"closed": summary.get("closed"), "errors": summary.get("errors"),
                     "close_calls": len(broker.close_calls), "state": after.state},
        "problems": problems,
    }


def case_orphaned_position(db: Path) -> dict:
    """The ledger says finished; the broker still holds it. Report, never guess."""
    broker = FakeBroker()
    engine = _engine(broker, db)
    result = evaluated()
    trade = _open(engine, result, envelope())

    # Write the trade off as closed while the position is still at the broker.
    stale = ManagedTrade.from_row(engine.ledger.get_trade(trade.trade_id))
    stale.state = STATE_CLOSED
    engine._save(stale)

    summary = engine.reconcile()
    orphans = engine.orphaned_positions()

    problems = []
    if summary.get("orphaned", 0) != 1:
        problems.append(f"reconcile reported {summary.get('orphaned')} orphans, expected 1")
    if not orphans:
        problems.append("orphaned_positions() found nothing")
    elif orphans[0].get("trade_id") != trade.trade_id:
        problems.append(f"orphan names {orphans[0].get('trade_id')!r}, "
                        f"expected {trade.trade_id!r}")
    if broker.close_calls:
        problems.append("an orphan was closed without being asked")
    return {
        "case": "orphaned position",
        "expected": "reported once, not closed",
        "observed": {"orphaned": summary.get("orphaned"),
                     "orphan_trade_id": (orphans[0] or {}).get("trade_id") if orphans else None,
                     "close_calls": len(broker.close_calls)},
        "problems": problems,
    }


CASES = [
    ("duplicate", case_duplicate_text),
    ("gap", case_reconnect_gap),
    ("reject", case_broker_rejects),
    ("tp1", case_stop_move_after_tp1),
    ("tp3", case_tp3_closure),
    ("restart", case_restart_mid_trade),
    ("unreadable", case_unreadable_positions),
    ("orphan", case_orphaned_position),
]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keep", action="store_true",
                        help="keep the throwaway ledgers for inspection")
    args = parser.parse_args()

    root = Path(tempfile.mkdtemp(prefix="rade-delivery-"))
    print(f"ledgers: {root}\n")

    results, failures = [], []
    for tag, case in CASES:
        try:
            outcome = case(root / f"{tag}.sqlite")
        except Exception as exc:  # a case that cannot run is a failure, not a skip
            outcome = {"case": tag, "expected": "runs", "observed": None,
                       "problems": [f"{type(exc).__name__}: {exc}"]}
        results.append(outcome)
        print(f"== {outcome['case']}")
        print(f"   expected: {outcome['expected']}")
        print(f"   observed: {json.dumps(outcome['observed'], default=str)}")
        for problem in outcome["problems"]:
            print(f"   PROBLEM:  {problem}")
            failures.append(f"{outcome['case']}: {problem}")
        print()

    evidence = Path("docs/evidence") / (
        "delivery-cases-"
        f"{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H-%M-%SZ')}.json")
    evidence.parent.mkdir(parents=True, exist_ok=True)
    evidence.write_text(json.dumps({
        "read_at": datetime.now(timezone.utc).isoformat(),
        "broker": "in-memory double (tests.test_execution.FakeBroker)",
        "network": "none",
        "sizing": {"mode": "fixed_lots", "cap_lots": FIXED_LOTS,
                   "max_risk_usd": MAX_RISK_USD},
        "cases": results,
        "failures": failures,
    }, indent=2, default=str), encoding="utf-8")
    print(f"evidence: {evidence}")

    if failures:
        print(f"\n{len(failures)} problem(s) across {len(results)} cases")
        return 1
    print(f"\nall {len(results)} delivery cases behaved as specified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
