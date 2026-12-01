"""A notification the Bot API refuses for length is an alert nobody saw.

Three blocked alerts were recorded as ``failed`` with
``HTTP 400: Bad Request: message is too long`` on 2026-11-17/18. The retry
policy treats a 4xx as permanent, which is right, so the message was never
delivered. The send boundary now fits every message first.
"""
from __future__ import annotations

from rade.observer.notify import (
    MAX_MESSAGE_UNITS,
    TRUNCATION_MARK,
    BotFatherNotifier,
    fit_message,
)


def _units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


class Recorder:
    def __init__(self, status_code: int = 200):
        self.status_code = status_code
        self.text = ""
        self.payloads: list[dict] = []

    def __call__(self, url, **kwargs):
        self.payloads.append(kwargs.get("json") or {})
        return self


def test_a_short_message_is_sent_unchanged():
    assert fit_message("BLOCKED: risk too large") == "BLOCKED: risk too large"


def test_a_long_message_is_trimmed_under_the_limit():
    text = "HEAD " + ("x" * 6000) + " ORDER PLACED"
    fitted = fit_message(text)
    assert _units(fitted) <= MAX_MESSAGE_UNITS
    assert TRUNCATION_MARK in fitted


def test_the_tail_survives_because_it_says_what_happened():
    text = "[BLOCKED] blocked\n" + ("reason " * 900) + "\nno broker order was sent"
    fitted = fit_message(text)
    assert fitted.startswith("[BLOCKED] blocked")
    assert fitted.endswith("no broker order was sent")


def test_astral_characters_are_counted_as_two_units():
    # Telegram measures UTF-16; an emoji is two units, not one. Fitting by
    # len() would still overflow and the message would be rejected.
    text = "\U0001F600" * 3000
    fitted = fit_message(text)
    assert _units(fitted) <= MAX_MESSAGE_UNITS


def test_the_notifier_fits_before_it_posts():
    recorder = Recorder()
    notifier = BotFatherNotifier(token="T", chat_id="1", post=recorder)
    ok, _ = notifier.send("y" * 9000)
    assert ok is True
    sent = recorder.payloads[0]["text"]
    assert _units(sent) <= MAX_MESSAGE_UNITS
