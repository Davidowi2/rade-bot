"""Phase 3: fewer broker round-trips between a Telegram push and an order.

The pipeline already buys a quote and an equity read to size a signal. The
engine used to buy both again, then wrote the breaker state and scanned the
broker's whole order history before sending anything. Each of those was a
separate round-trip on the path that is supposed to leave in under two seconds.
"""
from __future__ import annotations

from datetime import datetime, timezone

from rade.observer.mirror_pipeline import MarketQuote, evaluate_message
from rade.execution.engine import trade_id_for

from tests.test_execution import (  # noqa: F401 - fixtures live with the engine tests
    INSTRUMENT,
    RISK,
    FakeBroker,
    engine_for,
    envelope,
    evaluated,
)


class CountingBroker(FakeBroker):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.quote_reads = 0
        self.equity_reads = 0
        self.history_reads = 0
        self.events: list[str] = []

    def quote(self):
        self.quote_reads += 1
        return super().quote()

    def equity(self):
        self.equity_reads += 1
        return super().equity()

    def orders(self, *, history=False):
        if history:
            self.history_reads += 1
        return super().orders(history=history)

    def place_market(self, **kwargs):
        self.events.append("order")
        return super().place_market(**kwargs)


def fresh_result(text=None):
    """A result whose pipeline quote is still inside the hand-off window."""
    from rade.observer.mirror_pipeline import MessageEnvelope

    now = datetime.now(timezone.utc)
    message = MessageEnvelope("@source", 100, 0, now, now,
                              text or envelope().text)
    result = evaluate_message(
        message,
        instrument=INSTRUMENT,
        risk=RISK,
        quote=MarketQuote(3915.0, 3915.0, now),
    )
    # Match production, where the listener's RiskConfig reads live equity once
    # per signal. The fixed paper equity in RISK must not be reused by guards.
    result.order_intent["equity_is_live"] = True
    return result


def test_the_pipeline_quote_and_equity_are_reused(tmp_path):
    broker = CountingBroker()
    engine, _, _ = engine_for(tmp_path, broker)
    result = fresh_result()

    outcome = engine.execute(result, envelope())

    assert outcome.get("executed") is True
    assert broker.quote_reads == 0, "the engine bought a second quote"
    assert broker.equity_reads == 0, "the engine bought a second equity read"
    assert result.order_intent["equity_at_sizing"] == 10_000.0


def test_a_stale_pipeline_quote_is_not_trusted(tmp_path):
    broker = CountingBroker()
    engine, _, _ = engine_for(tmp_path, broker)
    result = evaluated()  # its quote is stamped with the test fixture's old NOW

    outcome = engine.execute(result, envelope())

    assert outcome.get("executed") is True
    assert broker.quote_reads == 1, "an old quote must be re-read, not reused"


def test_the_breaker_write_happens_after_the_order(tmp_path):
    events: list[str] = []
    broker = CountingBroker()
    broker.events = events

    engine, ledger, _ = engine_for(tmp_path, broker)
    original = ledger.save_risk_state

    def record(**kwargs):
        events.append("risk")
        return original(**kwargs)

    ledger.save_risk_state = record

    outcome = engine.execute(fresh_result(), envelope())

    assert outcome.get("executed") is True
    assert events == ["order", "risk"], events


def test_the_order_history_is_read_once_per_process(tmp_path):
    broker = CountingBroker()
    engine, ledger, _ = engine_for(tmp_path, broker)
    result = fresh_result()
    outcome = engine.execute(result, envelope())
    trade_id = trade_id_for(result.event_key)

    assert outcome.get("executed") is True
    assert broker.history_reads == 1

    # The management and announcement paths ask the same question again. It is
    # already answered in process, so the broker is not asked a second time.
    assert engine._existing_order(trade_id).id == outcome["order_id"]
    assert broker.history_reads == 1


def test_entry_latency_is_measured_on_every_outcome(tmp_path):
    broker = CountingBroker()
    engine, _, _ = engine_for(tmp_path, broker)

    outcome = engine.execute(fresh_result(), envelope())

    assert outcome["order_latency_ms"] >= 0
    assert outcome["channel_lag_ms"] >= 0
    assert outcome["order_latency_ms"] < 5000
