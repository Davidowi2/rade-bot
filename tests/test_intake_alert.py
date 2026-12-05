"""The alerter exists to end one specific silence, so these test that silence.

On 2026-12-04 the intake stopped receiving at 17:23 and nothing said so for
seventeen hours. The endpoint was green, the thread was alive, and the beat was
fresh. Each test below is one way that must not happen again.
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rade.observer.intake_alert import IntakeAlerter, _duration  # noqa: E402


class Recorder:
    """A notifier that keeps what it was told, and can refuse."""

    def __init__(self, ok: bool = True):
        self.ok = ok
        self.sent: list[str] = []
        self.failures = 0

    def send(self, text: str) -> tuple[bool, str]:
        if not self.ok:
            self.failures += 1
            return False, "telegram said no"
        self.sent.append(text)
        return True, "sent"


class FakeService:
    def __init__(self, state: dict):
        self.state = state

    def listener_state(self) -> dict:
        return self.state


def healthy_state() -> dict:
    return {"healthy": True, "reason": "listener is listening",
            "phase": "listening",
            "last_success_at": datetime.now(timezone.utc).isoformat(),
            "delivered_poll": 12, "delivered_push": 0}


def deaf_state(minutes: int = 41) -> dict:
    return {"healthy": False,
            "reason": f"no successful fetch for {minutes * 60}s (limit 300s)",
            "phase": "listening",
            "last_success_at": (datetime.now(timezone.utc)
                                - timedelta(minutes=minutes)).isoformat(),
            "delivered_poll": 0, "delivered_push": 0}


class Clock:
    def __init__(self, now: float = 1_000_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def build(state: dict, *, repeat_s: float = 1800.0, ok: bool = True):
    clock = Clock()
    notifier = Recorder(ok=ok)
    alerter = IntakeAlerter(service=FakeService(state), notifier=notifier,
                            repeat_s=repeat_s, clock=clock,
                            log=lambda *_: None)
    return alerter, notifier, clock


def test_a_healthy_intake_says_nothing():
    alerter, notifier, _ = build(healthy_state())

    assert alerter.check_once() == "ok"
    assert notifier.sent == []


def test_a_deaf_intake_sends_one_alert_that_names_the_reason():
    alerter, notifier, _ = build(deaf_state())

    assert alerter.check_once() == "alerted"
    assert len(notifier.sent) == 1
    body = notifier.sent[0]
    # The reason is the point: "503" would not have told anyone what broke.
    assert "no successful fetch" in body
    assert "41m" in body, body
    assert "not receiving" in body.lower()
    # A first alert has been "down" for no measurable time; saying "0s" makes
    # the message look broken at the moment it matters most.
    assert "down for: 0s" not in body


def test_a_long_outage_does_not_become_a_message_storm():
    alerter, notifier, clock = build(deaf_state())

    alerter.check_once()
    for _ in range(29):  # 29 minutes of checks, one a minute
        clock.advance(60)
        alerter.check_once()

    assert len(notifier.sent) == 1, "the operator was paged 30 times"


def test_a_long_outage_is_reminded_but_never_forgotten():
    alerter, notifier, clock = build(deaf_state())

    alerter.check_once()
    clock.advance(1801)
    assert alerter.check_once() == "repeated"

    assert len(notifier.sent) == 2
    assert "STILL DOWN" in notifier.sent[1]
    assert "31m" in notifier.sent[1] or "30m" in notifier.sent[1], notifier.sent[1]


def test_recovery_is_announced_once_and_then_it_goes_quiet():
    alerter, notifier, clock = build(deaf_state())

    alerter.check_once()
    clock.advance(600)
    alerter.service.state = healthy_state()

    assert alerter.check_once() == "recovered"
    assert "RECOVERED" in notifier.sent[-1]

    for _ in range(5):
        clock.advance(60)
        assert alerter.check_once() == "ok"
    assert len(notifier.sent) == 2


def test_a_second_outage_is_announced_again():
    """Flapping must page twice. Once-per-process would hide the second one."""
    alerter, notifier, clock = build(deaf_state())

    alerter.check_once()
    alerter.service.state = healthy_state()
    alerter.check_once()

    alerter.service.state = deaf_state()
    clock.advance(60)
    assert alerter.check_once() == "alerted"
    assert len([m for m in notifier.sent if "NOT RECEIVING" in m]) == 2


def test_an_alert_that_could_not_be_sent_is_retried_not_recorded():
    """An alert that never arrived must not be treated as delivered."""
    alerter, notifier, clock = build(deaf_state(), ok=False)

    assert alerter.check_once() == "alert failed"
    assert notifier.failures == 1

    notifier.ok = True
    clock.advance(60)
    assert alerter.check_once() == "alerted", "the outage was never announced"
    assert len(notifier.sent) == 1


def test_a_failing_telegram_does_not_stop_the_checker():
    """A broken notifier must not take the watchdog down with it."""
    alerter, notifier, clock = build(deaf_state())

    def explode(_text):
        raise RuntimeError("network down")

    notifier.send = explode
    assert alerter.check_once() == "alert failed"

    notifier.send = lambda text: (notifier.sent.append(text) or True, "sent")
    clock.advance(60)
    assert alerter.check_once() == "alerted"


def test_a_never_fetched_intake_says_so_instead_of_inventing_an_age():
    state = {"healthy": False, "reason": "no fetch has succeeded since startup",
             "phase": "listening", "last_success_at": None,
             "delivered_poll": 0, "delivered_push": 0}
    alerter, notifier, _ = build(state)

    alerter.check_once()
    assert "none since startup" in notifier.sent[0]


@pytest.mark.parametrize("seconds,expected", [
    (0, "0s"), (45, "45s"), (60, "1m 00s"), (3660, "1h 01m"), (7200, "2h 00m"),
])
def test_durations_read_like_a_person_wrote_them(seconds, expected):
    assert _duration(seconds) == expected


def test_it_does_not_page_during_the_first_interval():
    """A deploy must not page before the new process has had a chance to fetch."""
    import time as _time

    alerter, notifier, _ = build(deaf_state())
    alerter.every_s = 30.0
    alerter.start()
    try:
        _time.sleep(0.05)
        assert notifier.sent == []
    finally:
        alerter.stop()


def test_a_shutdown_is_not_an_outage():
    """Stopping the thread must not produce a message about a dead intake."""
    import time as _time

    alerter, notifier, _ = build(deaf_state())
    alerter.every_s = 0.01
    alerter.start()
    alerter.stop()
    _time.sleep(0.08)
    assert notifier.sent == []


def test_the_interval_and_repeat_can_be_configured(monkeypatch):
    from rade.observer.intake_alert import start_intake_alert

    monkeypatch.setenv("MIRROR_ALERT_EVERY_S", "15")
    monkeypatch.setenv("MIRROR_ALERT_REPEAT_S", "900")
    alerter = start_intake_alert(FakeService(healthy_state()), Recorder(),
                                 log=lambda *_: None)
    try:
        assert alerter.every_s == 15
        assert alerter.repeat_s == 900
    finally:
        alerter.stop()


def test_a_nonsense_interval_falls_back_instead_of_crashing(monkeypatch):
    from rade.observer.intake_alert import start_intake_alert

    monkeypatch.setenv("MIRROR_ALERT_EVERY_S", "every minute please")
    alerter = start_intake_alert(FakeService(healthy_state()), Recorder(),
                                 log=lambda *_: None)
    try:
        assert alerter.every_s == 60.0
    finally:
        alerter.stop()
