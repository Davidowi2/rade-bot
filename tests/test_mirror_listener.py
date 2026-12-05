"""Listener behaviour: duplicates, edits, gap fill, restart state, soak guard.

No network. The Telegram client is faked with the three methods the runtime
uses, so these tests exercise the logic that decides what gets stored.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from rade.observer.listener import MirrorListener, MirrorState, Runtime
from rade.observer.mirror_pipeline import (
    InstrumentSpec,
    MarketQuote,
    RiskConfig,
    SQLiteIntentLedger,
)

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 12, 12, 0, tzinfo=timezone.utc)
INSTRUMENT = InstrumentSpec("XAUUSD", 100, 0.01, 0.01, 50, units_confirmed=True)
RISK = RiskConfig(10_000, 0.005, 2.0)
SELL = "XAUUSD SELL NOW 3915\nSl : 3925\nTp : 3910\nTp : 3905\nTp : 3900"
BUY = "XAUUSD BUY NOW 3915\nSl : 3905\nTp : 3920\nTp : 3925\nTp : 3930"
SELL2 = "XAUUSD SELL NOW 3916\nSl : 3926\nTp : 3911\nTp : 3906\nTp : 3901"


def msg(mid=100, text=SELL, *, at=None, edited=None):
    # Posted "just now" unless a test says otherwise: the pipeline refuses a
    # signal older than MIRROR_MAX_SIGNAL_AGE_S, and a fixture dated yesterday
    # would be testing that refusal rather than whatever the test is about.
    return SimpleNamespace(id=mid, date=at or datetime.now(timezone.utc),
                           message=text, edit_date=edited)


def quote_now(bid=3915.0, ask=3915.0):
    # A real quote is stamped when it is fetched, which is after the message
    # arrives. Stamping it with the message time would (correctly) look stale.
    return lambda: MarketQuote(bid, ask, datetime.now(timezone.utc))


def make_listener(tmp_path, *, quote=None, notifier=None):
    ledger = SQLiteIntentLedger(tmp_path / "l.sqlite")
    return MirrorListener(
        channel="@source",
        ledger=ledger,
        instrument=INSTRUMENT,
        risk=RISK,
        notifier=notifier,
        quote_provider=quote,
        state=MirrorState(tmp_path / "state.json"),
        log=lambda *_: None,
    )


class FakeClient:
    def __init__(self, messages):
        self.messages = list(messages)
        self.connected = False
        self.handlers = []
        self.iter_calls = 0

    async def connect(self):
        self.connected = True

    async def disconnect(self):
        self.connected = False

    async def is_user_authorized(self):
        return True

    async def get_entity(self, channel):
        return channel

    async def get_messages(self, entity, **kwargs):
        """The newest messages, newest first - what Telethon returns."""
        limit = kwargs.get("limit") or 1
        newest = sorted(self.messages, key=lambda m: m.id, reverse=True)[:limit]
        return list(newest)

    async def iter_messages(self, entity, **kwargs):
        self.iter_calls += 1
        floor = kwargs.get("min_id") or 0
        for message in self.messages:
            if message.id > floor:
                yield message

    def add_event_handler(self, fn, event):
        self.handlers.append(fn)

    def remove_event_handler(self, fn):
        if fn in self.handlers:
            self.handlers.remove(fn)


class LateMessageClient(FakeClient):
    """Delivers a message only on the second fetch.

    That is what a poll looks like: the first gap fill finds nothing, and a
    later one picks up what arrived in between. No event is ever dispatched, so
    anything this test sees was delivered by the poll.
    """

    def __init__(self, messages, late):
        super().__init__(messages)
        self.late = late

    async def iter_messages(self, entity, **kwargs):
        self.iter_calls += 1
        floor = kwargs.get("min_id") or 0
        pool = list(self.messages)
        if self.iter_calls >= 2:
            pool.append(self.late)
        for message in pool:
            if message.id > floor:
                yield message


class NoLatestClient(FakeClient):
    """A client that cannot say where the channel currently ends."""

    get_messages = None


# --------------------------------------------------------------------------
# one message
# --------------------------------------------------------------------------

def test_market_signal_without_a_quote_is_blocked_but_stored(tmp_path):
    listener = make_listener(tmp_path)
    out = listener.process_message(msg())
    assert out["status"] == "blocked"
    assert out["quote_error"] == "no read-only quote provider configured"
    assert listener.ledger.counts() == {"blocked": 1}


def test_market_signal_with_a_quote_becomes_a_paper_intent(tmp_path):
    listener = make_listener(tmp_path, quote=quote_now(3915.1, 3915.3))
    out = listener.process_message(msg())
    assert out["status"] == "paper_intent"
    assert out["order_intent"]["filled"] is False
    assert out["order_intent"]["size_lots"] == 0.05


def test_a_failing_quote_provider_fails_closed(tmp_path):
    def boom():
        raise RuntimeError("broker unreachable")

    listener = make_listener(tmp_path, quote=boom)
    out = listener.process_message(msg())
    assert out["status"] == "blocked"
    assert "broker unreachable" in out["quote_error"]


def test_redelivery_is_a_duplicate(tmp_path):
    listener = make_listener(tmp_path, quote=quote_now())
    first = listener.process_message(msg())
    second = listener.process_message(msg())
    assert first["status"] == "paper_intent"
    assert second["status"] == "duplicate"
    assert listener.ledger.counts() == {"paper_intent": 1}


def test_a_redelivered_message_with_a_changed_body_is_a_conflict(tmp_path):
    listener = make_listener(tmp_path, quote=quote_now())
    listener.process_message(msg())
    out = listener.process_message(msg(text=SELL.replace("Sl : 3925", "Sl : 3920")))
    assert out["status"] == "conflict"
    assert out["requires_review"] is True


# --------------------------------------------------------------------------
# edits
# --------------------------------------------------------------------------

def test_edit_gets_the_next_revision_and_needs_review(tmp_path):
    listener = make_listener(tmp_path, quote=quote_now())
    listener.process_message(msg())
    out = asyncio.run(listener.on_edit(SimpleNamespace(message=msg(
        text=SELL.replace("Tp : 3900", "Tp : 3895"), edited=NOW + timedelta(minutes=1)))))
    assert out["status"] == "manual_review"
    assert out["order_intent"] is None
    assert listener.ledger.revision_for("@source", 100) == 1


def test_a_second_edit_gets_revision_two(tmp_path):
    listener = make_listener(tmp_path, quote=quote_now())
    listener.process_message(msg())
    for i, tp in enumerate(["3895", "3890"], start=1):
        asyncio.run(listener.on_edit(SimpleNamespace(message=msg(
            text=SELL.replace("Tp : 3900", f"Tp : {tp}"),
            edited=NOW + timedelta(minutes=i)))))
    assert listener.ledger.revision_for("@source", 100) == 2


def test_edit_of_a_message_never_seen_is_a_first_sighting(tmp_path):
    """An edit event for a message never stored is not an amendment.

    The amended text is all there is - the channel edits within seconds of
    posting - so it is traded at revision 0 rather than sent to a human.
    """
    listener = make_listener(tmp_path, quote=quote_now())
    out = asyncio.run(listener.on_edit(SimpleNamespace(message=msg(
        mid=555, edited=NOW + timedelta(seconds=2)))))
    assert out["status"] == "paper_intent"
    assert out["signal"]["first_seen_edited"] is True
    assert listener.ledger.revision_for("@source", 555) == 0


def test_an_edit_that_changed_nothing_is_not_stored_as_a_new_revision(tmp_path):
    """Telegram emits edit events for messages whose text is identical.

    Storing one as revision + 1 counted the message twice and sent a good
    signal to manual review, because an edit is never applied automatically.
    """
    listener = make_listener(tmp_path, quote=quote_now())
    listener.process_message(msg())
    before = listener.ledger.counts()
    out = asyncio.run(listener.on_edit(SimpleNamespace(message=msg(
        text=SELL, edited=NOW + timedelta(seconds=2)))))
    assert out["status"] == "unchanged"
    assert listener.ledger.revision_for("@source", 100) == 0
    assert listener.ledger.counts() == before


# --------------------------------------------------------------------------
# reconnect / gap fill
# --------------------------------------------------------------------------

def _runtime(tmp_path, messages, *, state=None, client=None, **kwargs):
    listener = make_listener(tmp_path, quote=quote_now())
    if state is not None:
        listener.state = state
    client = client or FakeClient(messages)
    return Runtime(client=client, listener=listener, channel="@source",
                   heartbeat_path=tmp_path / "beat.json", log=lambda *_: None, **kwargs)


def test_the_poll_delivers_a_message_when_no_push_arrives(tmp_path):
    """The delivery path when Telegram pushes nothing.

    Live push could not be observed in this deployment, so the poll has to
    stand on its own: a message that arrives while the listener is connected is
    fetched by the next gap fill, with no event involved.
    """
    client = LateMessageClient([msg(1)], msg(7))
    runtime = _runtime(tmp_path, [], client=client, start_at="latest",
                       catchup_every=0.05, reconnect_every=0)
    asyncio.run(runtime.run(seconds=1.2))

    assert runtime.events == 1, "the poll did not deliver the message"
    assert client.iter_calls >= 2, "the poll never ran"
    assert runtime.listener.ledger.counts().get("paper_intent") == 1


def test_the_poll_can_be_switched_off(tmp_path):
    client = LateMessageClient([msg(1)], msg(7))
    runtime = _runtime(tmp_path, [], client=client, start_at="latest",
                       catchup_every=0, reconnect_every=0)
    asyncio.run(runtime.run(seconds=1.2))

    assert runtime.events == 0
    assert client.iter_calls == 1, "a disabled poll still fetched"


def test_a_poll_that_finds_nothing_is_not_an_error(tmp_path):
    client = FakeClient([msg(1)])
    runtime = _runtime(tmp_path, [], client=client, start_at="100",
                       catchup_every=0.05, reconnect_every=0)
    asyncio.run(runtime.run(seconds=1.0))

    assert client.iter_calls >= 2
    assert runtime.errors == []


def test_a_failing_poll_does_not_stop_the_listener(tmp_path):
    class BrokenPollClient(FakeClient):
        async def iter_messages(self, entity, **kwargs):
            self.iter_calls += 1
            if self.iter_calls >= 2:
                raise RuntimeError("telegram is unhappy")
            for message in self.messages:
                if message.id > (kwargs.get("min_id") or 0):
                    yield message

    client = BrokenPollClient([msg(1)])
    runtime = _runtime(tmp_path, [], client=client, start_at="100",
                       catchup_every=0.05, reconnect_every=0)
    asyncio.run(runtime.run(seconds=1.0))

    assert any("poll" in error for error in runtime.errors)
    assert client.iter_calls >= 2


def test_gap_fill_processes_every_message_after_the_cursor(tmp_path):
    runtime = _runtime(tmp_path, [msg(1, text=SELL), msg(2, text=BUY), msg(3, text=SELL2)])
    seen = asyncio.run(runtime.gap_fill())
    assert seen == [1, 2, 3]
    assert runtime.events == 3


def test_a_catch_up_keeps_the_heartbeat_fresh(tmp_path):
    """A long replay must not look like a dead listener.

    On 2026-11-20 and 2026-11-25 Render replaced the instance with
    ``server_failed: HTTP health check failed with status code 503``. The
    health check reads the heartbeat file, and nothing wrote to it while a
    catch-up was running, so a backlog replay made a working listener look
    dead - and the replacement replayed the same backlog. The beat now comes
    from inside the loop.
    """
    runtime = _runtime(tmp_path, [msg(1, text=SELL), msg(2, text=BUY)])
    beat = tmp_path / "beat.json"
    assert not beat.exists()
    asyncio.run(runtime.gap_fill())
    assert beat.exists(), "no heartbeat was written during the catch-up"
    assert json.loads(beat.read_text())["phase"] == "catching_up"


def test_a_message_that_fails_mid_batch_is_retried_not_dropped(tmp_path):
    """A failure must leave the cursor below it, or the message is lost.

    Each message advances the cursor as it is handled, so a failure in the
    middle of a batch moved the cursor past every older message in that batch.
    The next pass starts above them, so the failed message was never retried -
    the one outcome the gap fill exists to prevent.
    """
    class ReverseClient(FakeClient):
        """Honors ``reverse`` the way Telethon does."""

        async def iter_messages(self, entity, **kwargs):
            floor = kwargs.get("min_id") or 0
            rows = [m for m in self.messages if m.id > floor]
            rows.sort(key=lambda m: m.id, reverse=bool(kwargs.get("reverse")))
            for message in rows:
                yield message

    class FlakyListener(MirrorListener):
        fail = True

        def process_message(self, message, *, source, revision=None):
            if self.fail and message.id == 2:
                raise RuntimeError("boom")
            return super().process_message(message, source=source, revision=revision)

    listener = FlakyListener(
        channel="@source",
        ledger=SQLiteIntentLedger(tmp_path / "l.sqlite"),
        instrument=INSTRUMENT, risk=RISK, notifier=None,
        quote_provider=quote_now(),
        state=MirrorState(tmp_path / "state.json"),
        log=lambda *_: None,
    )
    state_path = tmp_path / "state.json"
    runtime = Runtime(client=ReverseClient([msg(1, text=SELL), msg(2, text=BUY), msg(3, text=SELL2)]),
                      listener=listener, channel="@source",
                      heartbeat_path=tmp_path / "beat.json", log=lambda *_: None)

    assert asyncio.run(runtime.gap_fill()) == [1, 2, 3]
    assert runtime.listener.state.last_message_id == 1, \
        "the cursor moved past a message that never processed"
    assert runtime.listener.ledger.counts().get("paper_intent") == 2
    # The file matters as much as memory: restore_cursor() takes the larger of
    # the file and the stored cursor, so a file left ahead by a crashed batch
    # would skip the failed message just as surely.
    assert json.loads(state_path.read_text(encoding="utf-8"))["last_message_id"] == 1

    listener.fail = False
    assert asyncio.run(runtime.gap_fill()) == [2, 3]
    assert runtime.listener.ledger.counts().get("paper_intent") == 3, \
        "the message that failed was never retried"
    assert json.loads(state_path.read_text(encoding="utf-8"))["last_message_id"] == 3


def test_gap_fill_twice_stores_nothing_new(tmp_path):
    runtime = _runtime(tmp_path, [msg(1), msg(2)])
    asyncio.run(runtime.gap_fill())
    before = runtime.listener.ledger.counts()
    asyncio.run(runtime.gap_fill())
    assert runtime.listener.ledger.counts() == before


def test_gap_fill_starts_from_the_persisted_cursor(tmp_path):
    state = MirrorState(tmp_path / "state.json")
    state.advance(2)
    runtime = _runtime(tmp_path, [msg(1), msg(2), msg(3)], state=state)
    seen = asyncio.run(runtime.gap_fill())
    assert seen == [3]
    assert runtime.events == 1


def test_reconnect_fills_the_gap_it_could_have_missed(tmp_path):
    runtime = _runtime(tmp_path, [msg(1, text=SELL)])
    asyncio.run(runtime.connect())
    asyncio.run(runtime.gap_fill())
    runtime.client.messages.append(msg(2, text=BUY))   # arrives while disconnected
    asyncio.run(runtime.reconnect())
    assert runtime.reconnects == 1
    assert runtime.listener.ledger.counts() == {"paper_intent": 2}


# --------------------------------------------------------------------------
# state and heartbeat
# --------------------------------------------------------------------------

def test_state_survives_a_restart(tmp_path):
    path = tmp_path / "state.json"
    first = MirrorState(path)
    first.begin_run()
    first.advance(4321)
    second = MirrorState(path)
    assert second.last_message_id == 4321
    assert second.runs == 1


def test_a_corrupt_state_file_does_not_stop_the_listener(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{not json", encoding="utf-8")
    assert MirrorState(path).last_message_id == 0


def test_heartbeat_is_written(tmp_path):
    runtime = _runtime(tmp_path, [])
    runtime.heartbeat("listening")
    data = json.loads((tmp_path / "beat.json").read_text(encoding="utf-8"))
    assert data["phase"] == "listening"
    assert data["channel"] == "@source"


def test_heartbeat_is_throttled_while_listening(tmp_path):
    runtime = _runtime(tmp_path, [])
    runtime.heartbeat("listening")
    first = (tmp_path / "beat.json").read_text(encoding="utf-8")
    time.sleep(0.01)
    runtime.heartbeat("listening")
    assert (tmp_path / "beat.json").read_text(encoding="utf-8") == first


# --------------------------------------------------------------------------
# the guard against a second listener, and the absence of a write path
# --------------------------------------------------------------------------

def _load_script(name):
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "scripts" / "telegram_paper_listener.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_soak_guard_detects_an_active_listener(tmp_path, monkeypatch):
    module = _load_script("listener_script_guard")
    beat = tmp_path / "soak.json"
    beat.write_text(json.dumps({"phase": "listening", "channel": "@x"}), encoding="utf-8")
    monkeypatch.setattr(module, "SOAK_HEARTBEAT", beat)
    assert module.soak_is_active()["phase"] == "listening"


def test_soak_guard_ignores_a_stale_heartbeat(tmp_path, monkeypatch):
    module = _load_script("listener_script_stale")
    beat = tmp_path / "soak.json"
    beat.write_text(json.dumps({"phase": "listening"}), encoding="utf-8")
    old = time.time() - 3600
    import os
    os.utime(beat, (old, old))
    monkeypatch.setattr(module, "SOAK_HEARTBEAT", beat)
    assert module.soak_is_active() is None


# --------------------------------------------------------------------------
# the CLI's own guards
# --------------------------------------------------------------------------

def test_the_cli_blocks_when_the_contract_size_is_not_confirmed(tmp_path, monkeypatch,
                                                               capsys):
    import sys

    if not (ROOT / "data" / "rade.db").exists():
        pytest.skip("the local research database is not present")
    module = _load_script("listener_script_cli_unconfirmed")
    # A full-suite import can load .env on behalf of another module. The dry
    # run must still use its throwaway SQLite file, not the deployed Supabase
    # ledger, or the stored replay message looks like a duplicate.
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
    monkeypatch.delenv("MIRROR_REQUIRE_DURABLE_STORE", raising=False)
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.setenv("MIRROR_SQLITE_PATH", str(tmp_path / "l.sqlite"))
    monkeypatch.setattr(sys, "argv", ["telegram_paper_listener.py", "--dry-run",
                                      "--message-id", "18048"])
    assert module.main() == 0
    out = capsys.readouterr().out
    assert "not confirmed" in out
    assert "paper_intent" not in out


def test_the_cli_sizes_only_when_the_contract_size_is_confirmed(tmp_path, monkeypatch,
                                                               capsys):
    import sys

    if not (ROOT / "data" / "rade.db").exists():
        pytest.skip("the local research database is not present")
    module = _load_script("listener_script_cli_confirmed")
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
    monkeypatch.delenv("MIRROR_REQUIRE_DURABLE_STORE", raising=False)
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.setenv("MIRROR_SQLITE_PATH", str(tmp_path / "l.sqlite"))
    monkeypatch.setattr(sys, "argv", ["telegram_paper_listener.py", "--dry-run",
                                      "--message-id", "18048",
                                      "--contract-units-per-lot", "100",
                                      "--confirm-contract-units"])
    assert module.main() == 0
    out = capsys.readouterr().out
    assert "paper_intent" in out


def test_listener_module_contains_no_broker_write_call():
    """A paper phase that can call create_order is not a paper phase."""
    source = (ROOT / "src" / "rade" / "observer" / "listener.py").read_text(encoding="utf-8")
    for forbidden in ("create_order", "close_position", "modify_position", "place_order"):
        assert forbidden not in source


# --------------------------------------------------------------------------
# the cursor must survive an ephemeral disk
# --------------------------------------------------------------------------

def test_cursor_is_restored_from_the_store_when_the_file_is_gone(tmp_path):
    """A hosted restart has no local state file; the database is the cursor."""
    runtime = _runtime(tmp_path, [msg(1), msg(2), msg(3), msg(4), msg(5)])
    asyncio.run(runtime.connect())
    asyncio.run(runtime.gap_fill())
    assert runtime.listener.state.last_message_id == 5

    # simulate a restart: same database, but the state file is gone (Render's
    # disk is ephemeral, so this is the normal case after a redeploy)
    restarted = _runtime(tmp_path, [msg(1), msg(2), msg(3), msg(4), msg(5)],
                         state=MirrorState(tmp_path / "gone.json"))
    assert restarted.listener.state.last_message_id == 0
    assert restarted.restore_cursor() == 5
    assert asyncio.run(restarted.gap_fill()) == []
    assert restarted.events == 0


def test_cursor_restore_does_not_move_backwards(tmp_path):
    state = MirrorState(tmp_path / "state.json")
    state.advance(9)
    runtime = _runtime(tmp_path, [msg(1)], state=state)
    runtime.listener.process_message(msg(1))
    assert runtime.restore_cursor() == 9


# --------------------------------------------------------------------------
# the first activation must not import the channel's history
# --------------------------------------------------------------------------

def test_a_false_empty_first_read_does_not_import_the_history(tmp_path):
    """An empty answer must not be read as "the channel is empty".

    With a zero baseline the gap fill fetches with no ``min_id`` - the whole
    archive - which is exactly what the history switch exists to gate. Old calls
    would be recorded and notified even though the staleness guard refuses to
    trade them.
    """
    class EmptyChannel(FakeClient):
        async def get_messages(self, entity, **kwargs):
            return []

    runtime = _runtime(tmp_path, [], client=EmptyChannel([]), start_at="latest")
    asyncio.run(runtime.connect())
    with pytest.raises(RuntimeError):
        asyncio.run(runtime.establish_baseline())

    # Deliberately asked-for history still works.
    sub = tmp_path / "allowed"
    sub.mkdir()
    allowed = _runtime(sub, [], client=EmptyChannel([]), start_at="history",
                       allow_history_import=True)
    asyncio.run(allowed.connect())
    assert asyncio.run(allowed.establish_baseline()) == 0


def test_a_fresh_install_starts_from_the_newest_message(tmp_path):
    """Old calls must not become today's paper intents."""
    runtime = _runtime(tmp_path, [msg(1), msg(2), msg(3)])
    asyncio.run(runtime.connect())
    floor = asyncio.run(runtime.establish_baseline())
    assert floor == 3
    runtime.listener.state.advance(floor)
    seen = asyncio.run(runtime.gap_fill())
    assert seen == []
    assert runtime.events == 0
    assert runtime.listener.ledger.counts() == {}


def test_only_messages_posted_after_the_baseline_are_imported(tmp_path):
    runtime = _runtime(tmp_path, [msg(1), msg(2), msg(3)])
    asyncio.run(runtime.connect())
    floor = asyncio.run(runtime.establish_baseline())
    runtime.listener.state.advance(floor)
    runtime.client.messages.append(msg(4))
    seen = asyncio.run(runtime.gap_fill())
    assert seen == [4]
    assert runtime.events == 1


def test_an_explicit_start_at_imports_from_that_message(tmp_path):
    runtime = _runtime(tmp_path, [msg(1), msg(2), msg(3)], start_at="2")
    asyncio.run(runtime.connect())
    floor = asyncio.run(runtime.establish_baseline())
    assert floor == 2
    runtime.listener.state.advance(floor)
    assert asyncio.run(runtime.gap_fill()) == [3]


def test_importing_the_history_needs_a_second_switch(tmp_path):
    runtime = _runtime(tmp_path, [msg(1)], start_at="history")
    asyncio.run(runtime.connect())
    with pytest.raises(RuntimeError):
        asyncio.run(runtime.establish_baseline())
    runtime.allow_history_import = True
    assert asyncio.run(runtime.establish_baseline()) == 0


def test_an_unusable_start_setting_is_refused(tmp_path):
    runtime = _runtime(tmp_path, [msg(1)], start_at="yesterday")
    asyncio.run(runtime.connect())
    with pytest.raises(RuntimeError):
        asyncio.run(runtime.establish_baseline())


def test_a_zero_or_negative_start_id_is_refused(tmp_path):
    """Zero is the 'no cursor' sentinel: accepting it would import the archive."""
    for setting in ("0", "-1", "-9999"):
        runtime = _runtime(tmp_path, [msg(1)], start_at=setting)
        asyncio.run(runtime.connect())
        with pytest.raises(RuntimeError):
            asyncio.run(runtime.establish_baseline())
        assert runtime.listener.state.last_message_id == 0


def test_a_start_beyond_the_newest_message_warns(tmp_path):
    logs = []
    listener = make_listener(tmp_path, quote=quote_now())
    listener.log = logs.append
    client = FakeClient([msg(7)])
    runtime = Runtime(client=client, listener=listener, channel="@source",
                      heartbeat_path=tmp_path / "beat.json", log=logs.append,
                      start_at="9999")
    asyncio.run(runtime.connect())
    asyncio.run(runtime.establish_baseline())
    assert any("beyond the newest message" in line for line in logs)


def test_the_start_source_is_recorded_for_the_operator(tmp_path):
    runtime = _runtime(tmp_path, [msg(7)])
    asyncio.run(runtime.connect())
    asyncio.run(runtime.establish_baseline())
    assert runtime.listener.state.start_source == "latest:7"


def test_the_baseline_survives_a_wiped_disk(tmp_path):
    """The floor lives in the database, because the hosted disk is ephemeral."""
    runtime = _runtime(tmp_path, [msg(1), msg(2)])
    asyncio.run(runtime.connect())
    floor = asyncio.run(runtime.establish_baseline())
    runtime.save_cursor(floor)

    restarted = _runtime(tmp_path, [msg(1), msg(2)],
                         state=MirrorState(tmp_path / "gone.json"))
    assert restarted.listener.state.last_message_id == 0
    assert restarted.restore_cursor() == 2
    assert asyncio.run(restarted.gap_fill()) == []


def test_a_client_that_cannot_report_the_newest_message_refuses_to_start(tmp_path):
    runtime = _runtime(tmp_path, [msg(1)], client=NoLatestClient([msg(1)]))
    asyncio.run(runtime.connect())
    with pytest.raises(RuntimeError):
        asyncio.run(runtime.establish_baseline())


# --------------------------------------------------------------------------
# a failed reconnect must not keep reporting "listening"
# --------------------------------------------------------------------------

class BrokenReconnectClient(FakeClient):
    """Connects once, then refuses every reconnect."""

    def __init__(self, messages):
        super().__init__(messages)
        self.connects = 0

    async def connect(self):
        self.connects += 1
        if self.connects > 1:
            raise ConnectionError("telegram unreachable")
        self.connected = True


def test_a_failed_reconnect_is_reported_as_degraded(tmp_path):
    runtime = _runtime(tmp_path, [msg(1)], client=BrokenReconnectClient([msg(1)]))
    runtime.reconnect_every = 0.01
    asyncio.run(runtime.connect())
    runtime.client.connects = 1
    with pytest.raises(ConnectionError):
        asyncio.run(runtime.reconnect())
    runtime.reconnect_failed = True
    runtime.last_reconnect_error = "ConnectionError: telegram unreachable"
    assert runtime.phase() == "degraded"
    runtime.heartbeat("degraded")
    data = json.loads((tmp_path / "beat.json").read_text(encoding="utf-8"))
    assert data["phase"] == "degraded"
    assert data["reconnect_failed"] is True
    assert "telegram unreachable" in data["last_reconnect_error"]


def test_a_successful_reconnect_clears_the_degraded_state(tmp_path):
    runtime = _runtime(tmp_path, [msg(1)])
    runtime.reconnect_failed = True
    runtime.last_reconnect_error = "ConnectionError: boom"
    asyncio.run(runtime.connect())
    asyncio.run(runtime.reconnect())
    assert runtime.reconnect_failed is False
    assert runtime.last_reconnect_error is None
    assert runtime.phase() == "listening"


def test_one_unprocessable_message_does_not_stop_the_intake(tmp_path):
    """A message that raises is recorded and skipped; the rest still process.

    The live test-channel run found this: a rendering bug raised KeyError on the
    first stale signal, the exception escaped the loop, and the listener thread
    stopped - so every later signal would have gone unread while the heartbeat
    looked merely degraded. Losing one message is survivable; losing the intake
    is not.
    """
    runtime = _runtime(tmp_path, [msg(1), msg(2), msg(3)])
    real = runtime.listener.process_message
    calls = []

    def sometimes(message, **kwargs):
        calls.append(message.id)
        if message.id == 2:
            raise KeyError("stale")
        return real(message, **kwargs)

    runtime.listener.process_message = sometimes
    seen = asyncio.run(runtime.gap_fill())

    assert seen == [1, 2, 3], "the loop must reach the messages after the bad one"
    assert calls == [1, 2, 3]
    assert any("stale" in error for error in runtime.errors)
    stored = {row["message_id"] for row in runtime.listener.ledger.recent()}
    assert {1, 3} <= stored


def test_the_startup_line_says_whether_orders_are_placed(tmp_path):
    """The boot log must not contradict itself.

    The listener used to announce "no broker write path exists in this
    process" on every start, from the days when it was true. It stopped being
    true when the execution path was added, and the line then sat directly
    under "demo execution path started" in the same boot log. An operator
    reading the log could not tell which was true.
    """
    client = FakeClient([msg(1)])
    runtime = _runtime(tmp_path, [], client=client, start_at="latest",
                       catchup_every=0, reconnect_every=0)
    lines: list[str] = []
    runtime.log = lines.append

    asyncio.run(runtime.run(seconds=0.3))

    said = [line for line in lines if line.startswith("listening;")]
    assert said, "the listener never announced itself"
    assert "read-only" in said[0], \
        "with no executor the line must say the process is read-only"

    runtime = _runtime(tmp_path, [], client=client, start_at="latest",
                       catchup_every=0, reconnect_every=0)
    runtime.listener.executor = object()
    lines = []
    runtime.log = lines.append

    asyncio.run(runtime.run(seconds=0.3))

    said = [line for line in lines if line.startswith("listening;")]
    assert said, "the listener never announced itself"
    assert "read-only" not in said[0], \
        "with an executor the line must not claim there is no write path"
    assert "execution path active" in said[0]


class HangingClient(FakeClient):
    """A client whose fetch never answers and never raises.

    This is the 2026-12-04 shape: the server closed the socket under the
    request, Telethon's await stayed pending, and the thread sat inside it for
    seventeen hours while /livez answered 200.
    """

    async def iter_messages(self, entity, **kwargs):
        self.iter_calls += 1
        await asyncio.Event().wait()
        yield  # pragma: no cover - unreachable, the await never returns


def test_a_fetch_that_never_answers_is_abandoned(tmp_path):
    """No Telegram call may park the intake for ever."""
    listener = make_listener(tmp_path)
    runtime = Runtime(client=HangingClient([msg()]), listener=listener,
                      channel="@source", rpc_timeout=0.05)
    runtime.entity = "@source"

    started = time.monotonic()
    with pytest.raises(RuntimeError, match="did not answer"):
        asyncio.run(runtime.gap_fill())
    assert time.monotonic() - started < 2.0, "the deadline did not fire"


def test_a_connect_that_never_answers_is_abandoned(tmp_path):
    class HangingConnect(FakeClient):
        async def connect(self):
            await asyncio.Event().wait()

    listener = make_listener(tmp_path)
    runtime = Runtime(client=HangingConnect([msg()]), listener=listener,
                      channel="@source", rpc_timeout=0.05)

    started = time.monotonic()
    with pytest.raises(RuntimeError, match="did not answer"):
        asyncio.run(runtime.connect())
    assert time.monotonic() - started < 2.0


def _wait_until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def test_the_supervisor_replaces_a_wedged_intake(tmp_path):
    """A thread that is alive but silent must be replaced, not trusted.

    ``is_alive()`` is True for a wedged thread, which is why the supervisor
    watches the heartbeat instead.
    """
    from rade.observer.listener import ListenerSupervisor

    beat = tmp_path / "beat.json"
    spawned: list[int] = []
    release = threading.Event()

    def spawn():
        spawned.append(1)

        def worker():
            beat.write_text(json.dumps(
                {"beat_at": datetime.now(timezone.utc).isoformat()}),
                encoding="utf-8")
            release.wait(5)  # alive, but never beats again

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        return thread

    supervisor = ListenerSupervisor(
        spawn, heartbeat_path=beat, watchdog_every=0.02, stale_after=0.08,
        log=lambda *_: None).start()
    try:
        assert _wait_until(lambda: supervisor.restarts >= 1)
        assert len(spawned) >= 2, "no replacement was started"
    finally:
        supervisor.stop()
        release.set()


def test_the_supervisor_replaces_a_thread_that_exited(tmp_path):
    from rade.observer.listener import ListenerSupervisor

    spawned: list[int] = []

    def spawn():
        spawned.append(1)
        thread = threading.Thread(target=lambda: None, daemon=True)
        thread.start()
        thread.join()
        return thread

    supervisor = ListenerSupervisor(
        spawn, heartbeat_path=None, watchdog_every=0.02, stale_after=0.08,
        log=lambda *_: None).start()
    try:
        assert _wait_until(lambda: supervisor.restarts >= 1)
        assert len(spawned) >= 2
    finally:
        supervisor.stop()


# --------------------------------------------------------------------------
# batch 1: the intake must be able to say it is not receiving
# --------------------------------------------------------------------------

def test_a_completed_fetch_counts_as_a_delivery_even_with_no_messages(tmp_path):
    """A quiet channel is not a broken one.

    The intake stamp has to be the last *fetch*, not the last message. A weekend
    with no calls must not read as an outage, or the alarm becomes noise and
    gets ignored - which is how a real outage gets ignored too.
    """
    runtime = _runtime(tmp_path, [])
    asyncio.run(runtime.connect())
    asyncio.run(runtime.gap_fill())

    assert runtime.last_success_at is not None, "an empty fetch was not counted"
    assert runtime.delivered_poll == 1
    assert runtime.delivered_push == 0
    assert runtime.intake_age_s() is not None and runtime.intake_age_s() < 5


def test_the_poll_and_the_push_path_are_counted_separately(tmp_path):
    """The D3 measurement: which path actually delivers.

    A push count of zero after a busy day is the proof that the poll is the only
    delivery path, and it is what decides whether the poll interval can be
    relaxed or has to be tightened.
    """
    runtime = _runtime(tmp_path, [])
    asyncio.run(runtime.connect())
    asyncio.run(runtime.gap_fill())
    assert (runtime.delivered_push, runtime.delivered_poll) == (0, 1)

    asyncio.run(runtime.deliver(runtime.listener.on_new,
                                SimpleNamespace(message=msg(500))))
    assert runtime.delivered_push == 1, "a push was not counted"
    assert runtime.delivered_poll == 1


def test_a_failed_first_fetch_does_not_end_the_run(tmp_path):
    """One transient error at boot used to kill the listener for good.

    The exception left ``run()``, the thread died, and the supervisor started a
    replacement that failed identically. The poll retries from the persisted
    cursor, so the run has to survive the first failure and report degraded.
    """
    class FailsOnce(FakeClient):
        def __init__(self, messages):
            super().__init__(messages)
            self.calls = 0

        async def iter_messages(self, entity, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise ConnectionError("the first fetch fails")
            for message in self.messages:
                if message.id > (kwargs.get("min_id") or 0):
                    yield message

    runtime = _runtime(tmp_path, [msg(700)], client=FailsOnce([msg(700)]),
                       catchup_every=0.05, start_at="100")

    started = time.monotonic()
    asyncio.run(runtime.run(seconds=1.5))
    assert time.monotonic() - started < 8, "the run hung after the first failure"

    beat = json.loads((tmp_path / "beat.json").read_text(encoding="utf-8"))
    assert beat["phase"] == "stopped", "the run did not reach its own loop"
    assert runtime.errors and "first fetch" in runtime.errors[0]
    # The poll recovered it, so the message still arrived and the run is not
    # stuck reporting a connection failure that has since healed.
    assert runtime.listener.state.last_message_id >= 700
    assert runtime.reconnect_failed is False, "the recovery was never reported"


def test_a_superseded_runtime_stops_processing(tmp_path):
    """The supervisor cannot kill a wedged thread, so the thread must stand down.

    Both runtimes are handed the same MirrorListener, so a zombie that wakes up
    would share the cursor and the notifier. The generation is what makes it
    silent.
    """
    generation = {"value": 1}
    runtime = _runtime(tmp_path, [], generation=1,
                       generation_of=lambda: generation["value"])
    runtime.entity = "@source"

    generation["value"] = 2  # a replacement was spawned
    assert runtime.is_current() is False

    out = asyncio.run(runtime.deliver(runtime.listener.on_new,
                                      SimpleNamespace(message=msg(900))))
    assert out.get("status") == "superseded"
    assert runtime.listener.ledger.counts() == {}, "a zombie wrote to the ledger"
    assert asyncio.run(runtime.gap_fill()) == [], "a zombie replayed the channel"
    assert runtime.delivered_push == 0 and runtime.delivered_poll == 0


def test_a_superseded_runtime_does_not_write_the_heartbeat(tmp_path):
    """A zombie beat would make its own replacement look healthy."""
    generation = {"value": 1}
    runtime = _runtime(tmp_path, [], generation=1,
                       generation_of=lambda: generation["value"])
    runtime.heartbeat("listening")
    beat = tmp_path / "beat.json"
    first = beat.read_text(encoding="utf-8")

    generation["value"] = 2
    runtime.heartbeat("stopped")
    assert beat.read_text(encoding="utf-8") == first, \
        "a superseded runtime overwrote the beat"


def test_the_supervisor_backs_off_between_replacements(tmp_path):
    """Restarting every stale_after seconds for ever leaks a client per attempt."""
    from rade.observer.listener import ListenerSupervisor

    spawned: list[int] = []

    def spawn():
        spawned.append(1)
        thread = threading.Thread(target=lambda: None, daemon=True)
        thread.start()
        thread.join()  # exits immediately: the worst case for a supervisor
        return thread

    supervisor = ListenerSupervisor(
        spawn, heartbeat_path=None, watchdog_every=0.02, stale_after=0.05,
        restart_delay_s=0.4, max_restart_delay_s=0.4,
        log=lambda *_: None).start()
    try:
        assert _wait_until(lambda: len(spawned) >= 2, timeout=2.0)
        assert supervisor.consecutive_restarts >= 1
        # The next replacement is not allowed for another 0.4 s, so nothing may
        # appear inside this window.
        count = len(spawned)
        time.sleep(0.2)
        assert len(spawned) == count, (
            f"a replacement was spawned inside the backoff window: "
            f"{count} -> {len(spawned)}")
    finally:
        supervisor.stop()


# ---------------------------------------------------------------------------
# D3 - the poll interval, and what happens when Telegram says it is too fast
# ---------------------------------------------------------------------------

class FloodWait(Exception):
    """Stands in for telethon's FloodWaitError, which is duck-typed on purpose."""

    def __init__(self, seconds: float):
        super().__init__(f"A wait of {seconds} seconds is required")
        self.seconds = seconds


class FloodingClient(FakeClient):
    """The boot fetch works; every poll after it is refused with a flood wait."""

    def __init__(self, messages, seconds: float = 30.0):
        super().__init__(messages)
        self.seconds = seconds
        self.flooded = 0

    async def iter_messages(self, entity, **kwargs):
        self.iter_calls += 1
        if self.iter_calls == 1:
            return
            yield  # pragma: no cover - makes this an async generator
        self.flooded += 1
        raise FloodWait(self.seconds)


def test_a_flood_wait_slows_the_poll_instead_of_failing_it(tmp_path):
    """A rate limit is not a broken connection.

    Polling through a flood wait is what turns a short wait into a long ban,
    and recording it as a connection fault would turn it into a red intake and
    an alert. It is a slowdown, so it is treated as one.
    """
    client = FloodingClient([], seconds=30)
    runtime = _runtime(tmp_path, [], client=client, start_at="100",
                       catchup_every=0.05, reconnect_every=0)
    asyncio.run(runtime.run(seconds=1.2))

    assert client.flooded == 1, "the poll kept hammering through the wait"
    assert runtime.poll_interval == 30.0, (
        f"the interval did not widen to the demanded wait: {runtime.poll_interval}")
    assert runtime.reconnect_failed is False, (
        "a rate limit was recorded as a connection failure")
    assert any("flood wait" in e for e in runtime.errors), runtime.errors


def test_a_flood_wait_at_boot_does_not_mark_the_intake_degraded(tmp_path):
    """The first fetch can be refused too, and that is not a broken session."""
    class FloodOnBoot(FakeClient):
        async def iter_messages(self, entity, **kwargs):
            self.iter_calls += 1
            raise FloodWait(20)
            yield  # pragma: no cover

    runtime = _runtime(tmp_path, [], client=FloodOnBoot([]), start_at="100",
                       catchup_every=0.05, reconnect_every=0)
    asyncio.run(runtime.run(seconds=1.2))

    assert runtime.reconnect_failed is False, (
        "a flood wait at boot was reported as a failed connection")
    assert runtime.poll_interval >= 20.0


def test_the_interval_is_never_shorter_than_the_demanded_wait(tmp_path):
    runtime = _runtime(tmp_path, [])
    runtime.poll_interval = 3.0

    runtime.slow_down(30)
    assert runtime.poll_interval == 30.0


def test_the_interval_doubles_when_the_wait_is_short(tmp_path):
    runtime = _runtime(tmp_path, [])
    runtime.poll_interval = 3.0

    runtime.slow_down(1)
    assert runtime.poll_interval == 6.0


def test_the_interval_stops_at_the_ceiling(tmp_path):
    """A permanent limit must not turn the poll into a near-reconnect."""
    runtime = _runtime(tmp_path, [])
    runtime.poll_interval = 50.0

    runtime.slow_down(600)
    assert runtime.poll_interval == 60.0


def test_a_clean_run_walks_the_interval_back_to_the_configured_one(tmp_path):
    """Backing off for ever would quietly reinstate the 15-second poll."""
    runtime = _runtime(tmp_path, [])
    runtime.catchup_every = 3.0
    runtime.poll_interval = 12.0

    for _ in range(19):
        runtime.note_poll_success()
    assert runtime.poll_interval == 12.0, "it narrowed before the evidence did"

    runtime.note_poll_success()
    assert runtime.poll_interval == 6.0

    for _ in range(20):
        runtime.note_poll_success()
    assert runtime.poll_interval == 3.0


def test_it_never_narrows_below_the_configured_interval(tmp_path):
    runtime = _runtime(tmp_path, [])
    runtime.catchup_every = 3.0
    runtime.poll_interval = 3.0

    for _ in range(60):
        runtime.note_poll_success()
    assert runtime.poll_interval == 3.0


def test_an_ordinary_error_is_not_mistaken_for_a_flood_wait():
    assert Runtime.flood_wait_seconds(ConnectionError("no route")) is None
    assert Runtime.flood_wait_seconds(TimeoutError()) is None
    assert Runtime.flood_wait_seconds(FloodWait(45)) == 45.0


def test_a_flood_wait_with_no_seconds_still_waits(tmp_path):
    class Nameless(Exception):
        pass

    Nameless.__name__ = "FloodWaitError"
    assert Runtime.flood_wait_seconds(Nameless()) == 1.0


def test_a_flood_wait_does_not_count_as_a_delivery(tmp_path):
    """The fetch did not happen, so the intake stamp must not move."""
    client = FloodingClient([], seconds=30)
    runtime = _runtime(tmp_path, [], client=client, start_at="100",
                       catchup_every=0.05, reconnect_every=0)
    asyncio.run(runtime.run(seconds=1.2))

    # Only the boot fetch delivered.
    assert runtime.delivered_poll == 1
    assert client.flooded == 1


# ---------------------------------------------------------------------------
# D3 - the poll interval, and what happens when Telegram says it is too fast
# ---------------------------------------------------------------------------

class FloodWait(Exception):
    """Stands in for telethon's FloodWaitError, which is duck-typed on purpose."""

    def __init__(self, seconds: float):
        super().__init__(f"A wait of {seconds} seconds is required")
        self.seconds = seconds


class FloodingClient(FakeClient):
    """The boot fetch works; every poll after it is refused with a flood wait."""

    def __init__(self, messages, seconds: float = 30.0):
        super().__init__(messages)
        self.seconds = seconds
        self.flooded = 0

    async def iter_messages(self, entity, **kwargs):
        self.iter_calls += 1
        if self.iter_calls == 1:
            return
            yield  # pragma: no cover - makes this an async generator
        self.flooded += 1
        raise FloodWait(self.seconds)


def test_a_flood_wait_slows_the_poll_instead_of_failing_it(tmp_path):
    """A rate limit is not a broken connection.

    Polling through a flood wait is what turns a short wait into a long ban,
    and recording it as a connection fault would turn it into a red intake and
    an alert. It is a slowdown, so it is treated as one.
    """
    client = FloodingClient([], seconds=30)
    runtime = _runtime(tmp_path, [], client=client, start_at="100",
                       catchup_every=0.05, reconnect_every=0)
    asyncio.run(runtime.run(seconds=1.2))

    assert client.flooded == 1, "the poll kept hammering through the wait"
    assert runtime.poll_interval == 30.0, (
        f"the interval did not widen to the demanded wait: {runtime.poll_interval}")
    assert runtime.reconnect_failed is False, (
        "a rate limit was recorded as a connection failure")
    assert any("flood wait" in e for e in runtime.errors), runtime.errors


def test_a_flood_wait_at_boot_does_not_mark_the_intake_degraded(tmp_path):
    """The first fetch can be refused too, and that is not a broken session."""
    class FloodOnBoot(FakeClient):
        async def iter_messages(self, entity, **kwargs):
            self.iter_calls += 1
            raise FloodWait(20)
            yield  # pragma: no cover

    runtime = _runtime(tmp_path, [], client=FloodOnBoot([]), start_at="100",
                       catchup_every=0.05, reconnect_every=0)
    asyncio.run(runtime.run(seconds=1.2))

    assert runtime.reconnect_failed is False, (
        "a flood wait at boot was reported as a failed connection")
    assert runtime.poll_interval >= 20.0


def test_the_interval_is_never_shorter_than_the_demanded_wait(tmp_path):
    runtime = _runtime(tmp_path, [])
    runtime.poll_interval = 3.0

    runtime.slow_down(30)
    assert runtime.poll_interval == 30.0


def test_the_interval_doubles_when_the_wait_is_short(tmp_path):
    runtime = _runtime(tmp_path, [])
    runtime.poll_interval = 3.0

    runtime.slow_down(1)
    assert runtime.poll_interval == 6.0


def test_the_interval_stops_at_the_ceiling(tmp_path):
    """A permanent limit must not turn the poll into a near-reconnect."""
    runtime = _runtime(tmp_path, [])
    runtime.poll_interval = 50.0

    runtime.slow_down(600)
    assert runtime.poll_interval == 60.0


def test_a_clean_run_walks_the_interval_back_to_the_configured_one(tmp_path):
    """Backing off for ever would quietly reinstate the 15-second poll."""
    runtime = _runtime(tmp_path, [])
    runtime.catchup_every = 3.0
    runtime.poll_interval = 12.0

    for _ in range(19):
        runtime.note_poll_success()
    assert runtime.poll_interval == 12.0, "it narrowed before the evidence did"

    runtime.note_poll_success()
    assert runtime.poll_interval == 6.0

    for _ in range(20):
        runtime.note_poll_success()
    assert runtime.poll_interval == 3.0


def test_it_never_narrows_below_the_configured_interval(tmp_path):
    runtime = _runtime(tmp_path, [])
    runtime.catchup_every = 3.0
    runtime.poll_interval = 3.0

    for _ in range(60):
        runtime.note_poll_success()
    assert runtime.poll_interval == 3.0


def test_an_ordinary_error_is_not_mistaken_for_a_flood_wait():
    assert Runtime.flood_wait_seconds(ConnectionError("no route")) is None
    assert Runtime.flood_wait_seconds(TimeoutError()) is None
    assert Runtime.flood_wait_seconds(FloodWait(45)) == 45.0


def test_a_flood_wait_with_no_seconds_still_waits(tmp_path):
    class Nameless(Exception):
        pass

    Nameless.__name__ = "FloodWaitError"
    assert Runtime.flood_wait_seconds(Nameless()) == 1.0


def test_a_flood_wait_does_not_count_as_a_delivery(tmp_path):
    """The fetch did not happen, so the intake stamp must not move."""
    client = FloodingClient([], seconds=30)
    runtime = _runtime(tmp_path, [], client=client, start_at="100",
                       catchup_every=0.05, reconnect_every=0)
    asyncio.run(runtime.run(seconds=1.2))

    # Only the boot fetch delivered.
    assert runtime.delivered_poll == 1
    assert client.flooded == 1


def test_the_client_is_told_not_to_absorb_flood_waits(tmp_path):
    """Telethon sleeps a flood wait under 60s without raising or logging.

    Measured in production: a 15-second poll ran every 30.4s with nothing in the
    log, because the wait was taken inside the client. Setting the threshold to
    zero is what makes the wait an exception the runtime can see and honour.
    """
    client = FakeClient([])
    runtime = _runtime(tmp_path, [], client=client)
    asyncio.run(runtime.connect())

    assert getattr(client, "flood_sleep_threshold", None) == 0, (
        "the client will silently swallow flood waits again")


def test_how_long_a_fetch_took_is_recorded(tmp_path):
    """At a 3-second interval the fetch cost decides the real latency."""
    runtime = _runtime(tmp_path, [], start_at="100",
                       catchup_every=0.05, reconnect_every=0)
    asyncio.run(runtime.run(seconds=1.2))

    assert runtime.last_fetch_s is not None, "the fetch was never timed"
    assert runtime.last_fetch_s >= 0


def test_the_client_is_told_not_to_absorb_flood_waits(tmp_path):
    """Telethon sleeps a flood wait under 60s without raising or logging.

    Measured in production: a 15-second poll ran every 30.4s with nothing in the
    log, because the wait was taken inside the client. Setting the threshold to
    zero is what makes the wait an exception the runtime can see and honour.
    """
    client = FakeClient([])
    runtime = _runtime(tmp_path, [], client=client)
    asyncio.run(runtime.connect())

    assert getattr(client, "flood_sleep_threshold", None) == 0, (
        "the client will silently swallow flood waits again")


def test_how_long_a_fetch_took_is_recorded(tmp_path):
    """At a 3-second interval the fetch cost decides the real latency."""
    runtime = _runtime(tmp_path, [], start_at="100",
                       catchup_every=0.05, reconnect_every=0)
    asyncio.run(runtime.run(seconds=1.2))

    assert runtime.last_fetch_s is not None, "the fetch was never timed"
    assert runtime.last_fetch_s >= 0
