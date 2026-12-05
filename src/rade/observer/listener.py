"""Telegram listener for the paper mirror.

The parts that must not be wrong:

* **No loss.** A reconnect is followed by an explicit gap fill
  (``iter_messages(min_id=last_seen)``), not just ``catch_up()``. Telethon's
  catch-up relies on the server keeping the update in its queue; an explicit
  fetch does not.
* **No duplication.** Every message goes through the ledger, whose unique
  constraint on ``(channel, message_id, revision)`` is the only authority.
* **No silent edits.** An edit gets ``revision + 1`` from the ledger, so it is
  stored separately and routed to review. A re-delivered message whose body
  changed under the same revision is reported as a conflict, not applied.
* **No broker writes.** There is no broker object in this module. The only
  broker interaction is an optional read-only quote callable.

The listener is intentionally unaware of exits: it produces intents, not
trades, and no exit policy has been approved.
"""
from __future__ import annotations

import asyncio
import functools
import json
import os
import signal
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from rade.observer.mirror_pipeline import (
    InstrumentSpec,
    MarketQuote,
    RiskConfig,
    envelope_from_telegram,
    parse_message_signal,
    process_once,
    text_hash,
)
from rade.observer.notify import (
    DEFAULT_ATTEMPTS,
    Notifier,
    notify_result,
    retry_failed_notifications,
)

#: How often the heartbeat file is written while the phase is unchanged.
#:
#: This was 30s, and that number lied. The file carries ``last_success_at``, so
#: with a 30s beat the stamp was up to 30s stale, and a poll actually running
#: every 3 seconds *measured* as one running every 30 - which is exactly the
#: wrong conclusion to reach while trying to measure latency. Five seconds
#: keeps the file honest about a fast poll without turning it into a write
#: every tick.
HEARTBEAT_INTERVAL_S = 5.0
#: How soon to try again after a failed reconnect, instead of waiting out the
#: whole reconnect interval with the intake disconnected.
RECONNECT_RETRY_DELAY_S = 30.0

#: The slowest the poll will run itself down to after Telegram asks for room.
#:
#: A 3-second poll is the delivery path (D3), so it is the thing that decides
#: how late a signal arrives. But polling through a flood wait extends the ban,
#: and a poll that backs off for ever would quietly become the 15-second poll
#: again. This ceiling keeps a rate limit a slowdown rather than an outage.
DEFAULT_MAX_POLL_INTERVAL_S = 60.0

#: Successful fetches needed before the widened interval is halved back.
#:
#: At the 3-second base this is a minute of clean polling per step, so the poll
#: returns to full speed within a few minutes of a limit clearing instead of
#: staying slow for the rest of the process's life.
POLL_RECOVERY_SUCCESSES = 20

#: The default first-activation start point: the newest message in the channel
#: at the moment of the first connect. Nothing older is imported.
START_FROM_LATEST = "latest"

#: How long one Telegram call may stay unanswered before it is abandoned.
#:
#: Telethon puts no deadline on ``connect``, ``get_entity`` or a history fetch.
#: A socket that closes under a request leaves the await pending for ever, and
#: the loop stops beating while the process still serves HTTP. That is what
#: happened on 2026-12-04: the listener logged "reconnecting" at 17:23:54, the
#: server closed the connection at 17:25:24, and the thread sat inside that
#: await until the operator looked - seventeen hours later - while ``/livez``
#: answered 200 the whole time. A deadline turns that silence into an exception
#: the loop can retry.
DEFAULT_RPC_TIMEOUT_S = 90.0

#: How often the supervisor looks at the intake, and how stale the heartbeat
#: has to be before the thread is replaced.
DEFAULT_WATCHDOG_EVERY_S = 30.0
DEFAULT_STALE_AFTER_S = 180.0

#: How long the intake may go without a **successful fetch** before it is
#: reported unhealthy.
#:
#: A heartbeat proves the loop is being scheduled. It does not prove the loop is
#: receiving anything: on 2026-12-04 the thread was wedged and the beat froze,
#: and the opposite failure is just as quiet - the loop ticks, every poll
#: raises, and the beat stays fresh. Measured on a client that could never
#: deliver, the old health rule answered ``healthy=True`` with zero messages
#: received. This budget is what separates "connected" from "ticking".
DEFAULT_INTAKE_MAX_AGE_S = 300.0

#: Restart backoff for the supervisor: 5 s, 10 s, 20 s, 40 s, then 60 s.
#:
#: Without it, a listener that cannot connect is replaced every
#: ``stale_after`` seconds for ever, each attempt holding a client and an event
#: loop. A network outage becomes a leak.
DEFAULT_RESTART_DELAY_S = 5.0
DEFAULT_MAX_RESTART_DELAY_S = 60.0


def _now() -> datetime:
    return datetime.now(timezone.utc)


class MirrorState:
    """Persisted cursor. A restart resumes instead of replaying the archive."""

    def __init__(self, path: str | Path | None):
        self.path = Path(path) if path else None
        self.last_message_id = 0
        self.runs = 0
        # How the start point was decided ("latest:18786", "id:18048", ...).
        # It is written down so an operator can see where the mirror began.
        self.start_source = ""
        if self.path and self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                self.last_message_id = int(data.get("last_message_id") or 0)
                self.runs = int(data.get("runs") or 0)
                self.start_source = str(data.get("start_source") or "")
            except (ValueError, OSError):
                # A corrupt cursor must not stop the listener; it only means
                # the first catch-up window is larger.
                self.last_message_id = 0

    def advance(self, message_id: int, *, persist: bool = True) -> None:
        """Move the cursor, but only once the move is on disk.

        The in-memory cursor used to be advanced *before* the write. When the
        write failed - a locked file, a full disk, a syncing folder - the
        message was left unclaimed in the ledger while the cursor had already
        moved past it, and ``save_cursor`` then persisted that skipped position
        to the store. The gap fill promises that an unprocessed message is
        retried on the next pass; that promise only holds if a failed write
        rolls the cursor back.

        ``persist=False`` moves only the in-memory cursor. The gap fill uses it
        while working through a batch so that a crash halfway through cannot
        leave the *file* ahead of a message that never processed - the file is
        written once, afterwards, to the position the batch actually reached.
        """
        if message_id <= self.last_message_id:
            return
        previous = self.last_message_id
        self.last_message_id = message_id
        if not persist:
            return
        try:
            self._write()
        except Exception:
            self.last_message_id = previous
            raise

    def begin_run(self) -> None:
        self.runs += 1
        self._write()

    def rewind(self, message_id: int) -> None:
        """Move the cursor back, in memory only.

        Used when a batch turns out to contain an unprocessed message: the
        per-message advances made during the batch are discarded so the cursor
        can be set to the true high-water mark. Re-processing what was already
        stored is safe - the ledger dedupes on (channel, message_id, revision).
        """
        self.last_message_id = min(self.last_message_id, int(message_id))

    def _write(self) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        try:
            self._write_tmp(tmp)
            os.replace(tmp, self.path)
        except Exception:
            # A half-written cursor file must not be left behind looking like
            # the real one.
            try:
                tmp.unlink()
            except OSError:
                pass
            raise

    def _write_tmp(self, tmp: Path) -> None:
        tmp.write_text(json.dumps({
            "last_message_id": self.last_message_id,
            "runs": self.runs,
            "start_source": self.start_source,
            "updated_at": _now().isoformat(),
        }, indent=2), encoding="utf-8")


@dataclass
class MirrorListener:
    channel: str
    ledger: Any
    instrument: InstrumentSpec
    risk: RiskConfig
    notifier: Notifier | None = None
    quote_provider: Callable[[], MarketQuote] | None = None
    state: MirrorState = field(default_factory=lambda: MirrorState(None))
    log: Callable[[str], None] = print
    notify_attempts: int = DEFAULT_ATTEMPTS
    #: Optional demo execution engine. When absent the listener is exactly the
    #: paper mirror it was before: it produces intents and nothing else.
    executor: Any = None
    #: Whether "Tp N hit" messages are classified as exit announcements. Off,
    #: they are recorded as the ordinary recaps every deployed database
    #: accepts; on, they carry the exit_announcement status, which requires
    #: migration 0008 and is what the executor and the shadow observer act on.
    copy_exits: bool = False
    #: Optional shadow observer. It measures the call without placing an order,
    #: and runs whether or not live execution is enabled.
    shadow: Any = None
    #: Set while a catch-up batch is running, so per-message cursor moves are
    #: held in memory and the file is written once at the end. See
    #: :meth:`MirrorState.advance`.
    defer_cursor_writes: bool = False

    # -- per message ------------------------------------------------------
    def process_message(self, message: Any, *, revision: int | None = None,
                        source: str = "telegram_live") -> dict:
        """Validate, record and (maybe) notify for one Telegram message."""
        mid = int(message.id)
        if revision is None:
            # 0 for a message never stored; the stored revision for a
            # redelivery, so the ledger reports a duplicate rather than
            # inventing revision 1.
            revision = self.ledger.revision_for(self.channel, mid)

        envelope = envelope_from_telegram(
            message, channel=self.channel, revision=revision, source=source,
        )

        quote: MarketQuote | None = None
        quote_error: str | None = None
        parsed = parse_message_signal(envelope.text)
        if parsed and parsed.get("entry_type") == "market":
            if self.quote_provider is None:
                quote_error = "no read-only quote provider configured"
            else:
                try:
                    quote = self.quote_provider()
                except Exception as exc:  # fail closed, keep the message
                    quote_error = f"{type(exc).__name__}: {exc}"

        result = process_once(
            envelope, ledger=self.ledger, instrument=self.instrument,
            risk=self.risk, quote=quote, quote_error=quote_error,
            exit_announcements=self.copy_exits,
        )

        # The shadow observer runs beside live execution, never instead of it.
        # It records calls and the trader's announced exits on the event row,
        # so the decision can be made from measured fills rather than archive
        # labels. A shadow failure must not lose the message or stop trading.
        if self.shadow is not None and not result.duplicate:
            try:
                self.shadow.observe(result, envelope)
            except Exception as exc:  # pragma: no cover - defensive boundary
                self.log(f"shadow observer failed for id={mid}: "
                         f"{type(exc).__name__}: {exc}")

        # Execution happens only for a newly stored event. A redelivery is a
        # duplicate and has already been acted on; re-running it would be the
        # one path that could double a position.
        execution: dict | None = None
        if self.executor is not None and not result.duplicate:
            try:
                execution = self.executor.execute(result, envelope)
            except Exception as exc:
                # A broker failure must not lose the message: the event is
                # already stored, and the engine's ledger records the failure.
                execution = {"executed": False,
                             "error": f"{type(exc).__name__}: {exc}"}
                self.log(f"execution error for id={mid}: {execution['error']}")

        # The notification goes out *after* execution, because it reports what
        # happened. It used to be sent before, which is why every message ended
        # with "no broker order was sent" whether or not one had been placed.
        notification = {"notified": False, "kind": None, "reason": "notifier not configured"}
        if self.notifier is not None:
            notification = notify_result(result, self.notifier, ledger=self.ledger,
                                         source=source, attempts=self.notify_attempts,
                                         execution=execution)

        payload = {
            **result.to_dict(),
            "channel": self.channel,
            "source": source,
            "quote_error": quote_error,
            "notification": notification,
        }
        if execution is not None:
            payload["execution"] = execution
        self.state.advance(mid, persist=not self.defer_cursor_writes)
        # The lag is logged because it is the number that decides whether a
        # limit of 900 s is ever doing anything: a healthy poll delivers in
        # ~15 s, and only a service that was not running produces minutes. The
        # quote error is logged in full here; the ledger keeps only its type, so
        # the reason column stays groupable.
        lag = ""
        if envelope.posted_at is not None:
            lag_s = (envelope.received_at - envelope.posted_at).total_seconds()
            lag = f" lag={lag_s:.0f}s"
        self.log(
            f"{source} id={mid} rev={revision} -> {result.status}{lag}"
            + (f" ({result.reason})" if result.status != "paper_intent" else "")
            + (f" [quote_error: {quote_error}]" if quote_error else "")
        )
        return payload

    # -- notifications ----------------------------------------------------
    def retry_notifications(self, *, limit: int = 20) -> dict:
        """Re-send notifications whose last attempt failed.

        A send that failed is recorded as failed, never as delivered, so this
        pass has something to work with.
        """
        if self.notifier is None:
            return {"considered": 0, "sent": 0, "failed": 0, "skipped": 0}
        summary = retry_failed_notifications(self.ledger, self.notifier, limit=limit)
        if summary.get("sent") or summary.get("failed"):
            self.log(f"notification retry: {summary}")
        return summary

    # -- event handlers ---------------------------------------------------
    async def on_new(self, event: Any) -> dict:
        return self.process_message(event.message, source="telegram_live")

    async def on_edit(self, event: Any) -> dict:
        """Handle an edit event, unless the text did not actually change.

        Telegram emits an edit for a message whose text is identical - a link
        preview settling, a caption refresh. Storing that as revision + 1 has
        two costs: the message is counted twice, and an edit is never applied
        automatically, so a perfectly good signal would be sent to manual
        review for no reason. An edit that changed the text is still stored as
        a new revision, which is the case the rule exists for.
        """
        message = event.message
        mid = int(message.id)
        text = getattr(message, "message", None) or getattr(message, "text", None) or ""
        if self.ledger.stored_text_hash(self.channel, mid) == text_hash(text):
            return {"status": "unchanged", "message_id": mid,
                    "reason": "an edit event arrived with identical text"}
        stored = self.ledger.revision_for(self.channel, mid)
        # An edit of a message this pipeline never stored is a first sighting,
        # not an amendment: the amended text is all there is, and the channel
        # edits within seconds of posting. Only a revision on top of a message
        # we already hold is an amendment to an intent we may be managing.
        never_stored = self.ledger.stored_text_hash(self.channel, mid) is None
        revision = 0 if never_stored else stored + 1
        return self.process_message(message, revision=revision,
                                    source="telegram_edit")


@dataclass
class Runtime:
    """Connection lifecycle: connect, gap fill, periodic reconnect, stop."""

    client: Any
    listener: MirrorListener
    channel: str
    reconnect_every: float = 900.0
    heartbeat_path: Path | None = None
    log: Callable[[str], None] = print
    #: First-activation start point: "latest" (default), a message id, or
    #: "history" (which needs allow_history_import).
    start_at: str | None = None
    allow_history_import: bool = False
    notify_retry_every: float = 300.0
    #: How often to poll for new messages, independently of the reconnect.
    #:
    #: Live push cannot be relied on. In this deployment the client received
    #: nothing while connected, and saw the backlog only when it asked:
    #: ``catch_up=True`` replayed ids 15-17 on connect but never delivered id 18,
    #: posted seconds later. Two connections sharing one auth key (the listener
    #: and the poster) is one plausible cause, and it cannot be ruled out here,
    #: but the conclusion is the same either way: if the copier's only delivery
    #: path is catch-up, then the catch-up interval *is* the latency, and it has
    #: to fit inside the signal-age limit.
    #:
    #: ``0`` disables the poll and leaves push as the only path.
    catchup_every: float = 15.0
    #: Deadline for one Telegram call. ``0`` disables the deadline, which is
    #: only useful in tests that drive the runtime by hand.
    rpc_timeout: float = DEFAULT_RPC_TIMEOUT_S
    #: The generation this runtime belongs to, and a reader for the newest one.
    #:
    #: The supervisor cannot kill a wedged thread, so it starts a replacement.
    #: Both then hold a client and both are handed the same ``MirrorListener``.
    #: A superseded runtime must stop writing: the ledger suppresses duplicate
    #: events, but notifications are not idempotent and the cursor is a single
    #: file. ``generation_of`` is how it learns it is no longer current.
    generation: int = 0
    generation_of: Callable[[], int] | None = None

    def __post_init__(self) -> None:
        self.entity = None
        self.started_at = _now()
        self.reconnects = 0
        self.events = 0
        self.errors: list[str] = []
        self._stop = False
        self._last_beat = 0.0
        self.baseline = 0
        # A failed reconnect leaves the process alive but not connected to
        # Telegram. Reporting "listening" then would keep the health check
        # green through an outage.
        self.reconnect_failed = False
        self.last_reconnect_error: str | None = None
        # The last time a fetch or a push actually *delivered*. A heartbeat
        # alone proves the loop is scheduled, not that anything is arriving.
        self.last_success_at: datetime | None = None
        # Which path delivered: the D3 measurement. A push count of zero after
        # a busy day is the proof that the poll is the only delivery path.
        self.delivered_push = 0
        self.delivered_poll = 0
        self._on_new_handler: Any = None
        self._on_edit_handler: Any = None
        # The interval the poll actually runs at. It starts at the configured
        # value and only widens when Telegram says the poll is too fast.
        self.poll_interval = float(self.catchup_every)
        self._successes_since_flood = 0
        # How long the last successful fetch took. At a 3-second interval this
        # is the number that decides the real latency: if a fetch costs 30s,
        # the interval is decoration.
        self.last_fetch_s: float | None = None

    def is_current(self) -> bool:
        """Whether this runtime is still the one allowed to write.

        A runtime with no ``generation_of`` is always current, which keeps the
        hand-driven tests and the single-thread path unchanged.
        """
        if self.generation_of is None:
            return True
        return self.generation_of() == self.generation

    def note_delivery(self, *, push: bool) -> None:
        self.last_success_at = _now()
        if push:
            self.delivered_push += 1
        else:
            self.delivered_poll += 1

    def intake_age_s(self) -> float | None:
        if self.last_success_at is None:
            return None
        return max(0.0, (_now() - self.last_success_at).total_seconds())

    @staticmethod
    def flood_wait_seconds(exc: BaseException) -> float | None:
        """How long Telegram asked us to wait, if this is a flood wait.

        Duck-typed rather than imported. The listener is driven by fake clients
        in the tests and must not grow a hard dependency on telethon's error
        module just to recognise one exception by name.
        """
        if "Flood" not in type(exc).__name__:
            return None
        try:
            seconds = float(getattr(exc, "seconds", 0) or 0)
        except (TypeError, ValueError):
            seconds = 0.0
        return max(seconds, 1.0)

    def slow_down(self, wait: float) -> None:
        """Widen the poll after Telegram asks for room.

        Sleeping the demanded time is the only response that does not extend
        the ban; polling through it is how a short wait becomes a long one. The
        interval doubles, is never shorter than the wait itself, and stops at
        ``DEFAULT_MAX_POLL_INTERVAL_S``.
        """
        self._successes_since_flood = 0
        self.poll_interval = min(DEFAULT_MAX_POLL_INTERVAL_S,
                                 max(float(wait), self.poll_interval * 2))

    def note_poll_success(self) -> None:
        """Walk a widened interval back down after sustained clean polling."""
        if self.poll_interval <= self.catchup_every:
            return
        self._successes_since_flood += 1
        if self._successes_since_flood < POLL_RECOVERY_SUCCESSES:
            return
        self._successes_since_flood = 0
        self.poll_interval = max(float(self.catchup_every),
                                 self.poll_interval / 2)
        self.log(f"poll recovered to every {self.poll_interval:.0f}s")

    async def deliver(self, handler: Callable[[Any], Any], event: Any) -> dict:
        """Run one push handler, unless this runtime has been superseded.

        The wrapper is a method rather than a closure so the guard can be
        exercised directly: a superseded runtime must not write to the ledger,
        must not notify, and must not count a delivery it did not make.
        """
        if not self.is_current():
            return {"status": "superseded"}
        outcome = await handler(event)
        if outcome.get("status") not in ("duplicate", "unchanged", "error"):
            self.note_delivery(push=True)
        return outcome

    def request_stop(self) -> None:
        self._stop = True

    # -- connection -------------------------------------------------------
    async def _bounded(self, awaitable: Any, what: str) -> Any:
        """Run one Telegram call under a deadline.

        Without this a half-open socket parks the whole intake inside an await
        that never returns and never raises, so nothing above it can notice.
        """
        if self.rpc_timeout <= 0:
            return await awaitable
        try:
            return await asyncio.wait_for(awaitable, timeout=self.rpc_timeout)
        except asyncio.TimeoutError:
            raise RuntimeError(
                f"{what} did not answer within {self.rpc_timeout:.0f}s"
            ) from None

    async def connect(self) -> None:
        # Telethon absorbs any flood wait shorter than this threshold by
        # sleeping, without raising and without logging. The default is 60s, and
        # that is why a 15-second poll was measured running every 30.4s with no
        # error anywhere: the wait was being taken inside the client, so the
        # poll interval was never the binding constraint. Zero turns it into an
        # exception this runtime can see, log, and wait out deliberately.
        try:
            self.client.flood_sleep_threshold = 0
        except Exception:  # pragma: no cover - fake clients in tests
            pass
        await self._bounded(self.client.connect(), "connecting to Telegram")
        if hasattr(self.client, "is_user_authorized") and not await self._bounded(
                self.client.is_user_authorized(), "checking the Telegram session"):
            raise RuntimeError("Telegram session is not authorised; run the login flow first")
        self.entity = await self._bounded(
            self.client.get_entity(self.channel), "resolving the channel")

    async def latest_message_id(self) -> int:
        """The newest message id in the channel, or 0 when the channel is empty."""
        getter = getattr(self.client, "get_messages", None)
        if getter is None:
            # Without this the first activation cannot know where the channel
            # currently ends, and the only alternative left is importing the
            # whole archive. That is exactly what must not happen by accident.
            raise RuntimeError(
                "the Telegram client cannot report the newest message id, so the "
                "first-activation start point cannot be established"
            )
        messages = await getter(self.entity, limit=1)
        if not messages:
            return 0
        return int(getattr(messages[0], "id", 0) or 0)

    async def establish_baseline(self) -> int:
        """Decide where this channel's import starts.

        A fresh install has no cursor, and the channel's history is full of
        old calls. Importing them would turn yesterday's signals into today's
        paper intents and notifications, so the default start point is the
        newest message at the moment of the first connect: nothing older is
        imported.

        An explicit start point can be configured (``MIRROR_START_AT=<id>``),
        and importing the whole history at all takes a second, separate
        switch.
        """
        floor = self.listener.state.last_message_id
        if floor:
            return floor

        setting = (self.start_at or START_FROM_LATEST).strip().lower()
        if setting in {"history", "all"}:
            if not self.allow_history_import:
                raise RuntimeError(
                    "importing the channel history requires "
                    "MIRROR_ALLOW_HISTORY_IMPORT=1"
                )
            self.listener.state.start_source = "history"
            self.log("first activation: importing the whole channel history "
                     "(explicitly enabled); old calls will become intents")
            return 0

        if setting not in {"latest", "now", ""}:
            try:
                floor = int(setting)
            except ValueError:
                raise RuntimeError(
                    "MIRROR_START_AT must be 'latest', 'history' or a message id, "
                    f"not {setting!r}"
                )
            if floor <= 0:
                # Zero is the "no cursor" sentinel, so accepting it would leave
                # the cursor at zero and let the gap fill read the whole
                # archive - the one thing the history switch exists to prevent.
                raise RuntimeError(
                    f"MIRROR_START_AT={setting!r} is not a usable message id; "
                    "it must be positive. Importing the channel history needs "
                    "MIRROR_START_AT=history together with "
                    "MIRROR_ALLOW_HISTORY_IMPORT=1"
                )
            self.listener.state.start_source = f"id:{floor}"
            self.log(f"first activation: importing messages posted after id {floor}")
            try:
                latest = await self.latest_message_id()
            except Exception:
                latest = 0
            if latest and floor > latest:
                self.log(f"WARNING: the start point {floor} is beyond the newest "
                         f"message ({latest}); nothing will be imported until the "
                         "channel passes it")
            return floor

        latest = await self.latest_message_id()
        if latest <= 0 and not self.allow_history_import:
            # An empty answer is indistinguishable from a failed one. Treating
            # it as "the channel is empty" makes the gap fill fetch with no
            # min_id - the whole archive, which is exactly what the history
            # switch exists to gate. Old calls would be recorded and notified
            # even though the staleness guard would refuse to trade them.
            raise RuntimeError(
                "the channel reported no messages, so the first-activation "
                "start point cannot be established; importing the channel "
                "history by accident is worse than not starting. Retry, or set "
                "MIRROR_ALLOW_HISTORY_IMPORT=1 to import it deliberately."
            )
        self.listener.state.start_source = f"latest:{latest}"
        self.log(
            f"first activation: starting from the newest message (id {latest}); "
            "no earlier message will be imported"
        )
        return latest

    async def gap_fill(self) -> list[int]:
        """Fetch every message after the persisted cursor.

        This is the part that makes a reconnect lossless. It is safe to
        over-fetch: the ledger suppresses anything already stored.

        The cursor is moved once, afterwards, to the highest id with no
        unprocessed message below it. Letting each message advance the cursor as
        it is handled means a single failure in the middle of a batch moves the
        cursor past every older message in that batch, and the next pass starts
        above them - so the failed message is dropped for good. Processing in
        ascending order alone is not enough, because a failure still leaves a
        hole the cursor would otherwise jump over.
        """
        if not self.is_current():
            # A superseded runtime that woke up must not replay, must not
            # write the cursor, and must not notify. Returning nothing is
            # honest: this runtime has no claim on the channel any more.
            return []
        floor = self.listener.state.last_message_id
        seen: list[int] = []
        failed: list[int] = []
        kwargs: dict[str, Any] = {"reverse": False, "limit": None}
        if floor:
            kwargs["min_id"] = floor
        # Nothing is written to the cursor file while the batch runs. Writing it
        # per message would leave the file ahead of a message that failed, and a
        # crash halfway through would reload that position - losing the message
        # even though the batch never finished.
        self.listener.defer_cursor_writes = True
        last_beat = 0.0
        # The fetch is bounded per message rather than per batch: a long
        # backlog is legitimate and keeps beating the heartbeat from inside the
        # loop, while a socket that stops answering is not.
        iterator = self.client.iter_messages(self.entity, **kwargs)
        try:
            while True:
                try:
                    message = await self._bounded(
                        iterator.__anext__(), "fetching channel messages")
                except StopAsyncIteration:
                    break
                mid = int(message.id)
                payload = self._process_safely(message, source="catchup")
                seen.append(mid)
                if payload.get("status") == "error":
                    failed.append(mid)
                if payload.get("status") != "duplicate":
                    self.events += 1
                # A catch-up can run for minutes on a large backlog. Without a
                # beat from inside it the heartbeat file goes stale, /healthz
                # answers 503, Render replaces the instance mid-replay, and the
                # next start replays the same backlog - the restart loop that
                # made an outage look like a code fault. The listener is
                # demonstrably alive here, so it says so.
                now = time.monotonic()
                if now - last_beat >= HEARTBEAT_INTERVAL_S:
                    last_beat = now
                    self.heartbeat("catching_up")
        finally:
            self.listener.defer_cursor_writes = False
            aclose = getattr(iterator, "aclose", None)
            if aclose is not None:
                try:
                    await aclose()
                except Exception:
                    pass

        highest = max(seen) if seen else floor
        if failed:
            # Hold the cursor below the oldest message that did not process, so
            # the next pass starts at it and retries.
            highest = min(highest, min(failed) - 1)
        # Discard whatever the per-message handling did to the in-memory cursor;
        # the durable position is the one computed here.
        self.listener.state.rewind(floor)
        if highest > floor:
            self.listener.state.advance(highest)
        self.save_cursor(self.listener.state.last_message_id)
        # A completed fetch is a delivery even when it carried no messages: a
        # quiet channel is not a broken one, and treating silence as failure
        # would turn every weekend into an outage alarm.
        self.note_delivery(push=False)
        return seen

    def _process_safely(self, message: Any, *, source: str,
                        revision: int | None = None) -> dict:
        """Process one message without letting it take the intake down.

        An unexpected exception in one message - a rendering bug, a store
        error - used to propagate out of the loop and stop the listener, which
        means the copier silently stops copying until someone notices the
        heartbeat. A message that cannot be processed is recorded as an error
        and the next one is still handled; the message itself is left
        unclaimed, so a later catch-up will retry it.
        """
        try:
            return self.listener.process_message(
                message, revision=revision, source=source)
        except Exception as exc:
            detail = f"{type(exc).__name__}: {exc}"
            self.errors.append(f"process id={getattr(message, 'id', '?')}: {detail}")
            self.log(f"could not process id={getattr(message, 'id', '?')}: {detail}")
            return {"status": "error", "error": detail}

    def save_cursor(self, message_id: int) -> None:
        """Persist the start point in the store.

        The hosted disk is wiped on every restart, so the cursor has to live
        in the database as well as in the state file.
        """
        if message_id <= 0:
            return
        if not self.is_current():
            return
        ledger = self.listener.ledger
        if not hasattr(ledger, "save_cursor"):
            return
        try:
            ledger.save_cursor(self.channel, int(message_id),
                               source=self.listener.state.start_source)
        except Exception as exc:
            self.errors.append(f"cursor save: {type(exc).__name__}: {exc}")

    def restore_cursor(self) -> int:
        """Recover the cursor from the store when the local file is gone.

        A hosted deployment has an ephemeral disk, so the state file disappears
        on every restart. Without this, a restart would refetch the channel's
        entire history; with it, the restart resumes where the database says it
        stopped.
        """
        stored = 0
        ledger = self.listener.ledger
        if hasattr(ledger, "last_message_id"):
            try:
                stored = int(ledger.last_message_id())
            except Exception as exc:
                self.errors.append(f"cursor restore: {type(exc).__name__}: {exc}")
                stored = 0
        if hasattr(ledger, "load_cursor"):
            try:
                stored = max(stored, int(ledger.load_cursor(self.channel)))
            except Exception as exc:
                self.errors.append(f"cursor restore: {type(exc).__name__}: {exc}")
        if stored > self.listener.state.last_message_id:
            self.listener.state.last_message_id = stored
            self.log(f"cursor restored from the store: {stored}")
        return self.listener.state.last_message_id

    async def reconnect(self) -> None:
        self.log("reconnecting")
        try:
            await self._bounded(self.client.disconnect(),
                                "disconnecting from Telegram")
        except Exception:
            pass
        await self.connect()
        self.reconnects += 1
        await self.gap_fill()
        self.reconnect_failed = False
        self.last_reconnect_error = None
        self.log("reconnected; gap filled")

    def phase(self) -> str:
        """What monitoring is told about the intake.

        'degraded' means the process is up but not connected to Telegram: the
        reconnect failed and has not yet succeeded again.
        """
        return "degraded" if self.reconnect_failed else "listening"

    # -- heartbeat --------------------------------------------------------
    def heartbeat(self, phase: str) -> None:
        if not self.heartbeat_path:
            return
        # A superseded runtime must not write the beat. The supervisor watches
        # this file, so a zombie that kept beating would make its own
        # replacement look healthy - or, worse, make the replacement's silence
        # invisible.
        if not self.is_current():
            return
        now = time.time()
        if phase == "listening" and now - self._last_beat < HEARTBEAT_INTERVAL_S:
            return
        self._last_beat = now
        self.heartbeat_path.parent.mkdir(parents=True, exist_ok=True)
        self.heartbeat_path.write_text(json.dumps({
            "channel": self.channel,
            "phase": phase,
            "beat_at": _now().isoformat(),
            "started_at": self.started_at.isoformat(),
            "elapsed_s": round((_now() - self.started_at).total_seconds(), 1),
            "last_message_id": self.listener.state.last_message_id,
            "start_source": self.listener.state.start_source,
            "events": self.events,
            "reconnects": self.reconnects,
            "reconnect_failed": self.reconnect_failed,
            "last_reconnect_error": self.last_reconnect_error,
            "catchup_every_s": self.catchup_every,
            # What the poll is actually running at. Wider than catchup_every_s
            # only while Telegram is asking for room.
            "poll_interval_s": round(self.poll_interval, 1),
            "fetch_s": (round(self.last_fetch_s, 2)
                        if self.last_fetch_s is not None else None),
            "reconnect_every_s": self.reconnect_every,
            # Whether the intake is *receiving*, as opposed to merely ticking.
            "last_success_at": (self.last_success_at.isoformat()
                                if self.last_success_at else None),
            "intake_age_s": (round(self.intake_age_s(), 1)
                             if self.last_success_at else None),
            "delivered_push": self.delivered_push,
            "delivered_poll": self.delivered_poll,
            "generation": self.generation,
            "errors": self.errors[-3:],
        }, indent=2), encoding="utf-8")

    # -- main loop --------------------------------------------------------
    async def run(self, seconds: float | None = None) -> dict:
        from telethon import events as tl_events

        self.heartbeat("connecting")
        await self.connect()
        self.restore_cursor()

        # The handlers are wrapped so a superseded runtime stops processing.
        # Telethon matches handlers by identity on removal, so the wrappers are
        # kept and removed rather than the bound methods they wrap.
        self._on_new_handler = functools.partial(self.deliver, self.listener.on_new)
        self._on_edit_handler = functools.partial(self.deliver, self.listener.on_edit)
        self.client.add_event_handler(
            self._on_new_handler, tl_events.NewMessage(chats=self.entity))
        self.client.add_event_handler(
            self._on_edit_handler, tl_events.MessageEdited(chats=self.entity))

        # The start point is decided before the first fetch. On a fresh install
        # this is what stops the channel's history from being imported as
        # today's calls.
        floor = await self.establish_baseline()
        self.baseline = floor
        if floor:
            self.listener.state.advance(floor)
            self.save_cursor(floor)

        self.log(f"connected; catch-up from id {self.listener.state.last_message_id}")
        try:
            await self.gap_fill()
        except Exception as exc:
            wait = self.flood_wait_seconds(exc)
            if wait is not None:
                # The very first fetch can be refused for being too frequent.
                # That is not a broken session, so it must not mark the intake
                # degraded; it widens the interval and lets the loop retry.
                self.slow_down(wait)
                self.log(f"Telegram asked the first fetch to wait {wait:.0f}s; "
                         f"polling every {self.poll_interval:.0f}s")
            else:
                # One transient error here used to end the run: the exception
                # left ``run()``, the thread died, and the supervisor started a
                # replacement that failed the same way. The poll below retries
                # from the persisted cursor, so the honest answer is to say it
                # failed and keep the loop alive - the phase turns "degraded",
                # which is what health reads.
                detail = f"{type(exc).__name__}: {exc}"
                self.reconnect_failed = True
                self.last_reconnect_error = f"first fetch: {detail}"
                self.errors.append(f"first fetch: {detail}")
                self.log(f"the first fetch failed ({detail}); the poll will "
                         f"retry every {self.poll_interval:.0f}s")

        deadline = None if seconds is None else time.monotonic() + seconds
        next_reconnect = time.monotonic() + self.reconnect_every
        next_notify_retry = time.monotonic() + self.notify_retry_every
        next_catchup = time.monotonic() + self.catchup_every
        self.heartbeat(self.phase())
        self.log(f"listening; poll every {self.poll_interval:.0f}s, "
                 f"reconnect every {self.reconnect_every:.0f}s; "
                 + ("execution path active, orders are placed from this loop"
                    if getattr(self.listener, "executor", None) is not None else
                    "read-only, no broker write path in this process"))

        while not self._stop:
            if deadline is not None and time.monotonic() >= deadline:
                break
            if self.reconnect_every > 0 and time.monotonic() >= next_reconnect:
                next_reconnect = time.monotonic() + self.reconnect_every
                try:
                    await self.reconnect()
                except Exception as exc:
                    self.reconnect_failed = True
                    self.last_reconnect_error = f"{type(exc).__name__}: {exc}"
                    self.errors.append(f"reconnect: {type(exc).__name__}: {exc}")
                    self.log(f"reconnect failed: {type(exc).__name__}")
                    # Do not sit out the whole interval disconnected: try
                    # again shortly, and report the intake as degraded until
                    # a reconnect succeeds.
                    next_reconnect = time.monotonic() + RECONNECT_RETRY_DELAY_S
            if self.catchup_every > 0 and time.monotonic() >= next_catchup:
                # Scheduled on the adaptive interval, not the configured one: a
                # flood wait widens it, and a run of clean fetches narrows it
                # back. ``catchup_every`` stays the floor and the on/off switch.
                next_catchup = time.monotonic() + self.poll_interval
                # The poll is the delivery path when push does not arrive. It is
                # a plain gap fill, so it is idempotent: the ledger refuses
                # anything already stored, and a message the push path already
                # handled is a no-op here.
                started = time.monotonic()
                try:
                    filled = await self.gap_fill()
                    self.last_fetch_s = time.monotonic() - started
                    if self.last_fetch_s > max(2.0, self.poll_interval):
                        # Slower than the interval it is scheduled on: the
                        # cadence is set by the fetch, not by the timer, and
                        # saying so is the only way that is visible.
                        self.log(f"poll took {self.last_fetch_s:.1f}s "
                                 f"(interval {self.poll_interval:.0f}s)")
                    self.note_poll_success()
                    if self.reconnect_failed:
                        # A completed fetch is proof the connection works. The
                        # phase has been "degraded" since the failure, and it
                        # would stay that way for ever without this.
                        self.reconnect_failed = False
                        self.last_reconnect_error = None
                        self.log("intake recovered: a fetch completed")
                    if filled:
                        self.log(f"poll fetched {len(filled)} message(s): {filled}")
                except Exception as exc:
                    wait = self.flood_wait_seconds(exc)
                    if wait is not None:
                        # Not a connection fault: Telegram is telling us the
                        # poll is too fast. Wait exactly as long as it asked,
                        # then resume on the widened interval. Recording it as
                        # a failure would turn a rate limit into a red intake.
                        self.slow_down(wait)
                        next_catchup = time.monotonic() + wait
                        self.errors.append(f"poll: flood wait {wait:.0f}s")
                        self.log(f"Telegram asked the poll to wait {wait:.0f}s; "
                                 f"polling every {self.poll_interval:.0f}s from "
                                 f"now on")
                    else:
                        self.errors.append(f"poll: {type(exc).__name__}: {exc}")
                        self.log(f"poll failed: {type(exc).__name__}: {exc}")
            if self.notify_retry_every > 0 and time.monotonic() >= next_notify_retry:
                next_notify_retry = time.monotonic() + self.notify_retry_every
                try:
                    self.listener.retry_notifications()
                except Exception as exc:
                    self.errors.append(f"notify retry: {type(exc).__name__}: {exc}")
            self.heartbeat(self.phase())
            await asyncio.sleep(0.5)

        self.heartbeat("stopped")
        try:
            self.client.remove_event_handler(
                self._on_new_handler or self.listener.on_new)
            self.client.remove_event_handler(
                self._on_edit_handler or self.listener.on_edit)
        except Exception:
            pass
        try:
            await self._bounded(self.client.disconnect(),
                                "disconnecting from Telegram")
        except Exception:
            pass
        return {
            "events": self.events,
            "reconnects": self.reconnects,
            "errors": self.errors,
            "last_message_id": self.listener.state.last_message_id,
            "stopped_at": _now().isoformat(),
        }


def install_signal_handlers(runtime: Runtime, loop: asyncio.AbstractEventLoop | None = None) -> None:
    """Stop cleanly on SIGTERM/SIGINT so Render's redeploy does not cut a handler."""
    def _handler(signum, _frame):
        runtime.log(f"signal {signum}: stopping after the current message")
        runtime.request_stop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            (loop or asyncio.get_event_loop()).add_signal_handler(sig, _handler, sig, None)
        except (NotImplementedError, RuntimeError):
            # Windows proactor loop: fall back to the classic handler.
            try:
                signal.signal(sig, _handler)
            except (ValueError, OSError):  # not the main thread
                pass


class ListenerSupervisor:
    """Keeps the intake thread running, and replaces it when it stops answering.

    A single thread is not enough. The intake can fail in two shapes that look
    identical from outside, and neither one raises:

    * it exits - ``runtime.run()`` threw, the exception was logged once, and the
      thread is gone for the life of the process;
    * it wedges - an await never returns, so the thread is alive, the heartbeat
      is frozen, and ``thread.is_alive()`` answers True for ever.

    The second shape is the one that bit: on 2026-12-04 the listener stopped
    beating at 17:23:52 and was still "alive" seventeen hours later. Watching
    the heartbeat, not the thread, is what catches it.

    Restarting is safe by construction. The cursor is persisted and the ledger
    suppresses anything already stored, so a replacement re-reads at most one
    poll's worth of messages. Nothing here touches the broker.
    """

    def __init__(self, spawn: Callable[[], Any], *,
                 heartbeat_path: Path | None,
                 watchdog_every: float = DEFAULT_WATCHDOG_EVERY_S,
                 stale_after: float = DEFAULT_STALE_AFTER_S,
                 restart_delay_s: float = DEFAULT_RESTART_DELAY_S,
                 max_restart_delay_s: float = DEFAULT_MAX_RESTART_DELAY_S,
                 healthy_after_s: float = 600.0,
                 log: Callable[[str], None] = print) -> None:
        self._spawn = spawn
        self._heartbeat_path = Path(heartbeat_path) if heartbeat_path else None
        self._watchdog_every = max(1.0, float(watchdog_every))
        self._stale_after = max(1.0, float(stale_after))
        self._restart_delay_s = max(0.0, float(restart_delay_s))
        self._max_restart_delay_s = max(self._restart_delay_s,
                                        float(max_restart_delay_s))
        self._healthy_after_s = max(0.0, float(healthy_after_s))
        self._log = log
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Any = None
        self._spawned_at = _now()
        self._watchdog: Any = None
        self.restarts = 0
        #: How many replacements in a row without a healthy run between them.
        #: Reset once a worker has beaten for ``healthy_after_s``.
        self.consecutive_restarts = 0
        self._next_spawn_at = _now()

    # -- lifecycle --------------------------------------------------------
    def start(self) -> "ListenerSupervisor":
        with self._lock:
            self._spawned_at = _now()
            self._thread = self._spawn()
        self._watchdog = threading.Thread(
            target=self._watch, daemon=True, name="mirror-listener-watchdog")
        self._watchdog.start()
        return self

    def is_alive(self) -> bool:
        """Whether the *intake* is running, not whether the supervisor is.

        Monitoring reads this to decide if the process is doing its job, so it
        must report the worker's state rather than the supervisor's.
        """
        thread = self._thread
        return bool(thread is not None and thread.is_alive())

    def join(self, timeout: float | None = None) -> None:
        thread = self._thread
        if thread is not None:
            thread.join(timeout)

    def stop(self) -> None:
        self._stop.set()

    # -- watchdog ---------------------------------------------------------
    def _beat_age(self) -> float | None:
        """Seconds since the *current* worker last wrote a heartbeat.

        A beat left behind by a previous worker does not count: it is older
        than this worker's start and would otherwise make a fresh, healthy
        worker look stale on its first pass.
        """
        if self._heartbeat_path is None:
            return None
        try:
            data = json.loads(self._heartbeat_path.read_text(encoding="utf-8"))
            beat = datetime.fromisoformat(str(data["beat_at"]).replace("Z", "+00:00"))
        except Exception:
            return None
        if beat.tzinfo is None:
            beat = beat.replace(tzinfo=timezone.utc)
        if beat < self._spawned_at:
            return None
        return max(0.0, (_now() - beat).total_seconds())

    def _watch(self) -> None:
        while not self._stop.wait(self._watchdog_every):
            try:
                self._check()
            except Exception as exc:  # a watchdog must not die on its own watch
                self._log(f"intake watchdog error: {type(exc).__name__}: {exc}")

    def _check(self) -> None:
        with self._lock:
            since_spawn = (_now() - self._spawned_at).total_seconds()
            age = self._beat_age()
            if age is None:
                # No beat from this worker yet. Give it the grace period the
                # connect path needs before calling it stuck.
                age = since_spawn
            dead = not self.is_alive()
            if not dead and age <= self._stale_after:
                # A worker that has been beating for a while clears the
                # backoff: the next failure starts again from the short delay
                # rather than from wherever the last outage left it.
                if since_spawn >= self._healthy_after_s:
                    self.consecutive_restarts = 0
                return
            if _now() < self._next_spawn_at:
                # Backing off. Restarting a listener that cannot connect every
                # ``stale_after`` seconds for ever leaks a client and an event
                # loop per attempt, and turns a network outage into a process
                # that slowly fills with dead threads.
                return
            if dead:
                reason = "the intake thread has exited"
            else:
                reason = (f"the intake has not beaten for {age:.0f}s "
                          f"(limit {self._stale_after:.0f}s)")
            self.consecutive_restarts += 1
            delay = min(self._max_restart_delay_s,
                        self._restart_delay_s * (2 ** (self.consecutive_restarts - 1)))
            self._log(f"{reason}; starting a replacement intake thread "
                      f"(attempt {self.consecutive_restarts}, next allowed in "
                      f"{delay:.0f}s)")
            self._spawned_at = _now()
            self._thread = self._spawn()
            self.restarts += 1
            self._next_spawn_at = _now() + timedelta(seconds=delay)


def start_listener_thread(*, client_factory: Callable[[], Any], listener: MirrorListener,
                          channel: str, reconnect_every: float = 900.0,
                          heartbeat_path: Path | None = None,
                          log: Callable[[str], None] = print,
                          start_at: str | None = None,
                          allow_history_import: bool = False,
                          notify_retry_every: float = 300.0,
                          catchup_every: float = 15.0,
                          rpc_timeout: float = DEFAULT_RPC_TIMEOUT_S,
                          watchdog_every: float = DEFAULT_WATCHDOG_EVERY_S,
                          stale_after: float = DEFAULT_STALE_AFTER_S,
                          restart_delay_s: float = DEFAULT_RESTART_DELAY_S,
                          max_restart_delay_s: float = DEFAULT_MAX_RESTART_DELAY_S,
                          ) -> "ListenerSupervisor":
    """Run the listener in a daemon thread beside the HTTP service.

    Render's free tier offers web services only - there is no free background
    worker - so the listener shares the web process. The consequence is honest
    and unavoidable: a spin-down or restart kills the listener, and it resumes
    from the persisted cursor with the database suppressing duplicates. It is
    not a 24/7 listener and this function does not pretend otherwise.

    What it does promise is that a listener which dies or wedges inside a live
    process is replaced rather than left there, because a process that answers
    ``/livez`` while receiving nothing is the failure that is hardest to see.
    """

    #: The newest generation. Every spawn takes the next number, so a runtime
    #: from an earlier spawn can tell that it has been superseded.
    generation = {"value": 0}

    def _run(mine: int) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            runtime = Runtime(
                client=client_factory(), listener=listener, channel=channel,
                reconnect_every=reconnect_every, heartbeat_path=heartbeat_path, log=log,
                start_at=start_at, allow_history_import=allow_history_import,
                notify_retry_every=notify_retry_every, catchup_every=catchup_every,
                rpc_timeout=rpc_timeout,
                generation=mine,
                generation_of=lambda: generation["value"],
            )
            install_signal_handlers(runtime, loop)
            loop.run_until_complete(runtime.run())
        except Exception as exc:  # the HTTP service must survive a listener failure
            log(f"listener stopped: {type(exc).__name__}: {exc}")
        finally:
            try:
                loop.close()
            except Exception:
                pass

    def _spawn() -> "threading.Thread":
        generation["value"] += 1
        thread = threading.Thread(target=_run, args=(generation["value"],),
                                  daemon=True, name="mirror-listener")
        thread.start()
        return thread

    return ListenerSupervisor(
        _spawn, heartbeat_path=heartbeat_path,
        watchdog_every=watchdog_every, stale_after=stale_after,
        restart_delay_s=restart_delay_s,
        max_restart_delay_s=max_restart_delay_s, log=log,
    ).start()
