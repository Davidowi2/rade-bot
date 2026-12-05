"""Tell the operator when the intake stops receiving.

B6 made ``/healthz`` honest, but a truthful endpoint nobody is looking at is not
an alarm. The failure that cost 17 hours on 2026-12-04 was a wedged listener
inside a *live* process: the HTTP server answered, ``thread_alive`` was true,
and nothing was being received for the rest of the day.

An external probe cannot describe that. It sees a status code. This reads the
same fetch stamp the health rule reads, and it can say which part failed and for
how long - "no successful fetch for 41m (limit 300s), phase listening" is
actionable in a way that "503" is not.

What this does not cover: the whole process dying. Nothing inside a dead process
can report its own death, and that case belongs to whatever watches the URL from
outside. ``/healthz`` is now trustworthy for exactly that purpose.
"""
from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

DEFAULT_ALERT_EVERY_S = 60.0
#: How long to wait before repeating an alert that has not been fixed.
#:
#: Long enough that a 40-minute outage is three messages rather than forty, and
#: short enough that an outage lasting all night is not forgotten after one.
DEFAULT_ALERT_REPEAT_S = 1800.0


def _duration(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    if seconds < 60:
        return f"{seconds:.0f}s"
    minutes, rest = divmod(int(seconds), 60)
    if minutes < 60:
        return f"{minutes}m {rest:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def _age_of(stamp: Any) -> str:
    """How old a fetch stamp is, in words, or that there is not one."""
    if not stamp:
        return "none since startup"
    try:
        at = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return f"unreadable ({stamp!r})"
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return f"{_duration((datetime.now(timezone.utc) - at).total_seconds())} ago"


@dataclass
class IntakeAlerter:
    """Watches the intake's own health and says so in Telegram.

    The decision is one method, ``check_once()``, so the state machine can be
    tested without threads or sleeping: ``_loop`` only calls it.
    """

    service: Any
    notifier: Any
    every_s: float = DEFAULT_ALERT_EVERY_S
    repeat_s: float = DEFAULT_ALERT_REPEAT_S
    log: Callable[[str], None] = print
    clock: Callable[[], float] = time.time

    #: When the current outage was first seen, or ``None`` while healthy.
    _down_since: float | None = None
    #: When the last alert actually left the building. ``None`` means the last
    #: attempt failed, which is why it is retried on the next cycle.
    _last_alert_at: float | None = None
    _alerts: int = 0
    _thread: threading.Thread | None = None
    _stop: threading.Event = field(default_factory=threading.Event)

    # -- the decision -----------------------------------------------------
    def check_once(self) -> str:
        """One check. Returns what was done, which is what the tests assert."""
        state = self.service.listener_state()
        healthy = bool(state.get("healthy"))
        now = self.clock()

        if healthy:
            if self._down_since is None:
                return "ok"
            down_for = now - self._down_since
            self._down_since = None
            self._last_alert_at = None
            sent = self._send(
                "RADE INTAKE RECOVERED\n"
                f"signals are being received again after {_duration(down_for)}.\n"
                f"phase: {state.get('phase')}")
            return "recovered" if sent else "recovery failed"

        if self._down_since is None:
            # First sighting of this outage.
            self._down_since = now

        # ``_last_alert_at is None`` means no alert has *arrived* yet, either
        # because this is the first sighting or because the last attempt was
        # refused. Both are the first announcement, so both use the opening
        # wording - calling a retry a "reminder" would imply the operator had
        # already been told.
        if self._last_alert_at is None:
            sent = self._send(self._text(state, first=True))
            if sent:
                self._last_alert_at = now
                return "alerted"
            return "alert failed"

        if now - self._last_alert_at < self.repeat_s:
            return "holding"

        sent = self._send(self._text(state, first=False))
        if sent:
            self._last_alert_at = now
            return "repeated"
        return "repeat failed"

    # -- message ----------------------------------------------------------
    def _text(self, state: dict, *, first: bool) -> str:
        head = ("RADE INTAKE IS NOT RECEIVING" if first
                else "RADE INTAKE IS STILL DOWN")
        lines = [head,
                 f"reason: {state.get('reason')}",
                 f"phase: {state.get('phase')}",
                 f"last successful fetch: {_age_of(state.get('last_success_at'))}"]
        # "down for" is only meaningful once it has been down a while. On the
        # first alert it would always read "0s", which makes the message look
        # broken at exactly the moment it matters most.
        if not first and self._down_since is not None:
            lines.append(f"down for: {_duration(self.clock() - self._down_since)}")
        lines.append(f"polls delivered: {state.get('delivered_poll')}, "
                     f"pushes delivered: {state.get('delivered_push')}")
        lines.append("no new signal can be copied while this lasts.")
        return "\n".join(lines)

    def _send(self, text: str) -> bool:
        try:
            ok, detail = self.notifier.send(text)
        except Exception as exc:
            self.log(f"intake alert could not be sent: {type(exc).__name__}: {exc}")
            return False
        if ok:
            self._alerts += 1
            self.log(f"intake alert sent ({self._alerts} this process)")
            return True
        # A failed send is retried next cycle rather than swallowed: an alert
        # that never arrived must not be recorded as sent.
        self.log(f"intake alert was refused: {detail}")
        return False

    # -- lifecycle --------------------------------------------------------
    def start(self) -> "IntakeAlerter":
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="intake-alert")
        self._thread.start()
        return self

    def _loop(self) -> None:
        # The wait is first so the alerter never fires before the service has
        # had a chance to fetch anything.
        while not self._stop.wait(self.every_s):
            try:
                self.check_once()
            except Exception as exc:  # pragma: no cover - defensive
                self.log(f"intake alert check failed: {type(exc).__name__}: {exc}")

    def stop(self) -> None:
        self._stop.set()

    @property
    def alerts_sent(self) -> int:
        return self._alerts


def start_intake_alert(service: Any, notifier: Any,
                       log: Callable[[str], None] = print) -> IntakeAlerter:
    """Build the alerter from the environment and start it."""
    def number(name: str, default: float) -> float:
        try:
            return float(os.getenv(name, str(default)))
        except (TypeError, ValueError):
            return default

    alerter = IntakeAlerter(
        service=service, notifier=notifier,
        every_s=max(5.0, number("MIRROR_ALERT_EVERY_S", DEFAULT_ALERT_EVERY_S)),
        repeat_s=max(60.0, number("MIRROR_ALERT_REPEAT_S", DEFAULT_ALERT_REPEAT_S)),
        log=log,
    )
    log(f"intake alerter started: checking every {alerter.every_s:.0f}s, "
        f"repeating every {alerter.repeat_s / 60:.0f}m while down")
    return alerter.start()
