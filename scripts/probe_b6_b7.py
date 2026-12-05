"""Evidence probes for B6 (heartbeat blind spot) and B7 (management traffic).

Run with:  python scripts/probe_b6_b7.py

Neither probe touches the network or the broker. B6 runs the real listener
Runtime against a client that connects but can never deliver, and evaluates the
service's own health rule against the heartbeat it produces. B7 counts the
broker calls one management pass makes for a trade whose stop is waiting for
room.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT))

from rade.observer.listener import MirrorListener, MirrorState, Runtime  # noqa: E402
from rade.observer.mirror_pipeline import (  # noqa: E402
    InstrumentSpec, MarketQuote, RiskConfig, SQLiteIntentLedger,
)

INSTRUMENT = InstrumentSpec("XAUUSD", 100, 0.01, 0.01, 50, units_confirmed=True)
RISK = RiskConfig(10_000, 0.005, 2.0)


class DeafClient:
    """Connects, authorises, accepts handlers - and delivers nothing.

    Every poll raises. This is not the 2026-12-04 shape (a silent hang); it is
    the quieter one: the socket is fine, the connection is fine, and the fetch
    fails every single time.
    """

    def __init__(self) -> None:
        self.handlers = []
        self.fetches = 0

    async def connect(self) -> None:
        pass

    async def disconnect(self) -> None:
        pass

    async def is_user_authorized(self) -> bool:
        return True

    async def get_entity(self, channel):
        return channel

    def add_event_handler(self, *a, **k) -> None:
        pass

    def remove_event_handler(self, *a, **k) -> None:
        pass

    async def iter_messages(self, entity, **kwargs):
        self.fetches += 1
        # The first fetch - the one the runtime does before it starts listening
        # - answers with nothing. Everything after it fails, which is the shape
        # of a connection that is up but no longer usable.
        if self.fetches == 1:
            return
            yield  # pragma: no cover
        raise ConnectionError("the fetch never succeeds")


def probe_b6() -> None:
    print("=" * 72)
    print("B6 - can /healthz stay green while nothing is being received?")
    print("=" * 72)
    tmp = Path(tempfile.mkdtemp())
    beat = tmp / "heartbeat.json"
    ledger = SQLiteIntentLedger(tmp / "l.sqlite")
    listener = MirrorListener(
        channel="@source", ledger=ledger, instrument=INSTRUMENT, risk=RISK,
        notifier=None, quote_provider=None,
        state=MirrorState(tmp / "state.json"), log=lambda *_: None)
    runtime = Runtime(client=DeafClient(), listener=listener, channel="@source",
                      heartbeat_path=beat, catchup_every=0.2,
                      notify_retry_every=0, reconnect_every=3600,
                      start_at="100", log=lambda *_: None)

    captured: dict = {}

    async def go():
        task = asyncio.create_task(runtime.run())
        await asyncio.sleep(35.0)
        # Read the beat *while the loop is still running*: the runtime writes a
        # final "stopped" beat on the way out, which would hide the finding.
        if beat.exists():
            captured["state"] = json.loads(beat.read_text(encoding="utf-8"))
            captured["age"] = round(time.time() - beat.stat().st_mtime, 1)
        runtime.request_stop()
        try:
            await asyncio.wait_for(task, timeout=10)
        except asyncio.TimeoutError:
            task.cancel()

    asyncio.run(go())

    if "state" not in captured:
        print("no heartbeat was captured - probe inconclusive")
        return
    state = captured["state"]
    age = captured["age"]
    print(f"heartbeat phase      : {state.get('phase')}")
    print(f"heartbeat age        : {age}s (fresh)")
    print(f"last_success_at      : {state.get('last_success_at')}")
    print(f"intake_age_s         : {state.get('intake_age_s')}")
    print(f"delivered_push/poll  : {state.get('delivered_push')}/{state.get('delivered_poll')}")
    print(f"errors recorded      : {state.get('errors')}")

    # The service's own rule, against a real service object reading this beat.
    #
    # The budget is tightened to 10 s so the probe does not have to run for the
    # full 300 s default: the code path is identical, only the deadline moves.
    # Without this the probe would report "green" after 35 s and prove nothing,
    # which is the trap this whole exercise exists to close.
    # Evaluate the snapshot, not the live file. Once the runtime is stopped it
    # writes a final "stopped" beat, and a service pointed at that would report
    # "listener stopped" - true, but not the finding. The snapshot is the beat
    # as it looked while the loop was still running and still failing.
    snapshot = tmp / "beat_snapshot.json"
    snapshot.write_text(json.dumps(state), encoding="utf-8")

    try:
        os.environ["MIRROR_INTAKE_MAX_AGE_S"] = "10"
        from rade.observer.service import MirrorService
        service = MirrorService(ledger, token="probe", heartbeat_path=snapshot,
                                listener_expected=True)
        service.started_at = time.time() - 1000
        status, body = service.route("/healthz", {})
        listener_body = body["listener"]
        print(f"service health rule  : HTTP {status} "
              f"healthy={listener_body['healthy']} ({listener_body['reason']})")
        red = status == 503
    except Exception as exc:  # pragma: no cover
        print(f"service health rule  : could not be called ({exc})")
        red = None

    print()
    if red is True:
        print("Read: the intake received nothing after its first fetch and failed")
        print("every poll since, and health is RED. The beat is still fresh and")
        print("still says 'listening' - the beat alone would have been green, so")
        print("the fetch stamp is what catches it.")
    elif red is False:
        print("Read: health is GREEN while every poll fails. The fetch stamp is")
        print("not being written or not being read - the B6 fix is not working.")
    else:
        print("Read: inconclusive - the rule could not be evaluated.")


class CountingBroker:
    """Wraps the test broker and counts every call the manager makes."""

    NAMES = ("quote", "positions", "orders", "equity", "account_state",
             "spec", "modify_position", "close_position", "place_market",
             "open_trade", "position")

    def __init__(self, inner) -> None:
        self._inner = inner
        self.calls: dict[str, int] = {}
        for name in self.NAMES:
            if hasattr(inner, name):
                setattr(self, name, self._wrap(name, getattr(inner, name)))

    def _wrap(self, name, fn):
        def counted(*a, **k):
            self.calls[name] = self.calls.get(name, 0) + 1
            return fn(*a, **k)
        return counted

    def __getattr__(self, item):
        return getattr(self._inner, item)

    @property
    def inner(self):
        return self._inner


def probe_b7() -> None:
    print()
    print("=" * 72)
    print("B7 - what does one management pass cost while a stop waits for room?")
    print("=" * 72)
    from test_late_entry_exits import FakeBroker, _open_late_short
    from rade.execution.engine import ManagedTrade

    tmp = Path(tempfile.mkdtemp())
    inner = FakeBroker()
    broker = CountingBroker(inner)
    engine, ledger, trade_id, _ = _open_late_short(tmp, broker)

    # Five hundredths of room against a twenty-hundredths spread: the stop
    # cannot arm, so the leg is retried on every pass.
    inner.bid, inner.ask = 3908.75, 3908.95
    for _ in range(10):
        engine.manage_trade(ManagedTrade.from_row(ledger.get_trade(trade_id)))

    total = sum(broker.calls.values())
    print("broker calls over 10 passes:")
    for name, count in sorted(broker.calls.items()):
        print(f"  {name:<18} {count:>3}   ({count / 10:.1f} per pass)")
    print(f"  {'TOTAL':<18} {total:>3}   ({total / 10:.1f} per pass)")
    print()
    print(f"at MIRROR_MANAGE_EVERY_S=5 that is {total / 10 / 5:.2f} broker calls "
          f"per second, per waiting trade")
    print("and none of them changes anything: the leg is waiting for the market.")


if __name__ == "__main__":
    probe_b6()
    probe_b7()
