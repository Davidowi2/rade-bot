"""BotFather notification adapter.

The bot token and the destination chat id come from the backend environment.
They are never returned to a caller, never logged, and never placed in a
response body. Errors are scrubbed of the token before they are surfaced,
because the Telegram endpoint embeds the token in its URL and library
exceptions routinely echo the URL.
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Protocol

import requests

from rade.observer.mirror_pipeline import (
    STATUS_BLOCKED,
    STATUS_CONFLICT,
    STATUS_MANUAL_REVIEW,
    STATUS_PAPER_INTENT,
    STATUS_SKIPPED_MIN_LOT,
    STATUS_STALE,
    PipelineResult,
)

API_ROOT = "https://api.telegram.org"

#: Delay before the second attempt; each further attempt doubles it.
RETRY_BASE_DELAY_S = 0.5

#: Telegram rejects anything longer than 4096 UTF-16 code units with
#: HTTP 400 "Bad Request: message is too long", and the alert is simply lost -
#: it was recorded as failed and never seen. A blocked reason can quote the
#: whole refusal, which is long enough to cross the limit on its own.
MAX_MESSAGE_UNITS = 4096
TRUNCATION_MARK = "\n… (truncated) "

#: How many times a single notification is attempted before it is recorded as
#: failed. A failure is never silently swallowed.
DEFAULT_ATTEMPTS = 3

_HTTP_STATUS_RE = re.compile(r"^HTTP (\d{3})\b")

#: Which dispositions are worth a phone notification. Ignored and duplicate
#: outcomes are deliberately silent: at 37 messages/day most traffic is noise.
NOTIFY_STATUSES = {
    STATUS_PAPER_INTENT: "accepted",
    STATUS_MANUAL_REVIEW: "review",
    STATUS_CONFLICT: "review",
    STATUS_BLOCKED: "blocked",
    STATUS_SKIPPED_MIN_LOT: "blocked",
    # A stale signal is worth a message of its own: it means the listener was
    # away when the trader posted, which is the operator's problem, not the
    # market's.
    STATUS_STALE: "stale",
}


class Notifier(Protocol):
    def send(self, text: str) -> tuple[bool, str]:
        ...


def _units(text: str) -> int:
    """Length as Telegram counts it: UTF-16 code units, not code points."""
    return len(text.encode("utf-16-le")) // 2


def _take_head(text: str, budget: int) -> str:
    out: list[str] = []
    used = 0
    for char in text:
        width = 2 if ord(char) > 0xFFFF else 1
        if used + width > budget:
            break
        out.append(char)
        used += width
    return "".join(out)


def _take_tail(text: str, budget: int) -> str:
    out: list[str] = []
    used = 0
    for char in reversed(text):
        width = 2 if ord(char) > 0xFFFF else 1
        if used + width > budget:
            break
        out.append(char)
        used += width
    return "".join(reversed(out))


def fit_message(text: str, limit: int = MAX_MESSAGE_UNITS) -> str:
    """Trim a message to what the Bot API will accept.

    The head carries the header and the first sentence of the reason; the tail
    carries the execution line, which is the part the operator acts on. Cutting
    only the end would drop the one line that says whether an order was placed,
    so the middle is what gets dropped.
    """
    if _units(text) <= limit:
        return text
    budget = max(0, limit - _units(TRUNCATION_MARK))
    head_budget = budget * 3 // 5
    return (_take_head(text, head_budget)
            + TRUNCATION_MARK
            + _take_tail(text, budget - head_budget))


def _scrub(text: str, secret: str) -> str:
    if secret:
        text = text.replace(secret, "***")
    return text


@dataclass
class BotFatherNotifier:
    """Sends one message through the Bot API. Backend only."""

    token: str
    chat_id: str
    timeout: float = 10.0
    post: Callable[..., object] | None = None

    def __post_init__(self) -> None:
        self._post = self.post or requests.post

    def __repr__(self) -> str:
        return f"BotFatherNotifier(chat_id={self.chat_id!r})"

    def send(self, text: str) -> tuple[bool, str]:
        if not self.token or not self.chat_id:
            return False, "bot token or chat id is not configured"
        # Fit first, unconditionally: a message the API rejects for length is
        # not a delivery failure a retry can fix, and the alert is lost.
        text = fit_message(text)
        try:
            resp = self._post(
                f"{API_ROOT}/bot{self.token}/sendMessage",
                json={"chat_id": self.chat_id, "text": text, "disable_web_page_preview": True},
                timeout=self.timeout,
            )
        except Exception as exc:  # network error; the URL carries the token
            return False, _scrub(f"{type(exc).__name__}: {exc}", self.token)

        ok = getattr(resp, "status_code", 0) == 200
        if ok:
            return True, "sent"
        detail = ""
        try:
            detail = str(resp.text)[:200]
        except Exception:  # pragma: no cover - defensive
            pass
        return False, _scrub(f"HTTP {getattr(resp, 'status_code', '?')}: {detail}", self.token)


class RecordingNotifier:
    """In-memory notifier for tests and dry runs."""

    def __init__(self, ok: bool = True):
        self.ok = ok
        self.sent: list[str] = []

    def send(self, text: str) -> tuple[bool, str]:
        self.sent.append(text)
        return self.ok, "recorded"


def _execution_lines(execution: dict | None) -> list[str]:
    """What actually happened to this signal.

    This used to be the constant sentence "paper only; no broker order was
    sent", printed whether or not an order had been placed. On a live account
    that is the one line the operator has to be able to trust, so it is now
    derived from the execution result: an engine that placed an order says so,
    one that refused says why, and a process with no engine says it is paper.
    """
    if execution is None:
        return ["paper mode: no execution engine in this process, "
                "no broker order was sent"]
    if execution.get("executed"):
        detail = ", ".join(
            f"{label} {value}" for label, value in (
                ("trade", execution.get("trade_id")),
                ("order", execution.get("order_id")),
            ) if value
        )
        return [f"ORDER PLACED on the destination account"
                + (f" ({detail})" if detail else " (acknowledged)")]
    reason = execution.get("reason") or execution.get("error") or "no reason given"
    return [f"no broker order was sent: {reason}"]


def build_notification(result: PipelineResult,
                       execution: dict | None = None) -> str | None:
    """Render one message for a disposition, or ``None`` when it is silent."""
    kind = NOTIFY_STATUSES.get(result.status)
    if kind is None:
        return None

    signal = result.signal or {}
    intent = result.order_intent or {}
    # The header must agree with the execution lines below it. The first live
    # trade was announced as "[PAPER INTENT]" while its body said "ORDER
    # PLACED on the destination account" - the header described the pipeline's
    # disposition, not what actually happened, and on a live account the
    # header is the one word the operator reads first.
    executed = bool(execution and execution.get("executed"))
    header = {
        "accepted": "ORDER PLACED" if executed else "PAPER INTENT",
        "review": "MANUAL REVIEW",
        "blocked": "BLOCKED",
        "stale": "STALE",
    }[kind]

    lines = [f"[{header}] {result.status}", result.reason]
    if signal:
        side = str(signal.get("side", "")).upper()
        lines.append(
            f"{side} {signal.get('instrument')} {signal.get('entry_type')} "
            f"entry {signal.get('published_entry')} SL {signal.get('stop_loss')} "
            f"TPs {', '.join(str(x) for x in signal.get('take_profits') or [])}"
        )
    if intent:
        lines.append(
            f"{intent.get('size_lots')} lot, state {intent.get('order_state')}, "
            f"risk budget ${intent.get('risk_budget')}, filled={intent.get('filled')}"
        )
    lines.extend(_execution_lines(execution))
    return "\n".join(lines)


def _retryable(detail: str) -> bool:
    """Whether another attempt could plausibly succeed.

    A 4xx from the Bot API means the request itself is wrong - a malformed
    chat id, a revoked token - and repeating it only wastes time. 429 and 5xx
    are transient, and a transport error is simply unknown, so both are
    retried.
    """
    match = _HTTP_STATUS_RE.match(detail or "")
    if not match:
        return True
    code = int(match.group(1))
    return code == 429 or code >= 500


def send_with_retry(notifier: Notifier, text: str, *,
                    attempts: int = DEFAULT_ATTEMPTS,
                    backoff_s: float = RETRY_BASE_DELAY_S,
                    sleep: Callable[[float], None] = time.sleep) -> tuple[bool, str, int]:
    """Send once, then retry only what a retry could fix.

    Returns ``(ok, detail, tries)``. ``detail`` is the last failure reason, so
    the caller can store why the notification did not arrive.
    """
    tries_allowed = max(1, int(attempts))
    detail = "not attempted"
    for attempt in range(1, tries_allowed + 1):
        ok, detail = notifier.send(text)
        if ok:
            return True, detail, attempt
        if attempt >= tries_allowed or not _retryable(detail):
            break
        sleep(backoff_s * (2 ** (attempt - 1)))
    return False, detail, min(tries_allowed, attempt)


def notify_event(event_key: str, kind: str, text: str, notifier: Notifier, *,
                 ledger=None, source: str = "",
                 attempts: int = DEFAULT_ATTEMPTS,
                 backoff_s: float = RETRY_BASE_DELAY_S,
                 sleep: Callable[[float], None] = time.sleep) -> dict:
    """Send one lifecycle notification under the same slot rules.

    The slot is reserved as *pending* before the send and completed with the
    real outcome afterwards, exactly as :func:`notify_result` does. Only a
    real ``sent`` suppresses a resend, so a failed notification stays
    eligible for the retry pass.

    This is the entry point for the execution lifecycle, where each stage has
    its own message: the signal, the submission, the acceptance, the fill,
    a partial close, a stop move and the close are separate notifications,
    and a failure of one is retried without re-sending the others.
    """
    if source:
        text = f"{text}\nsource: {source}"

    store_error: str | None = None

    if ledger is not None and hasattr(ledger, "notification_status"):
        try:
            status = ledger.notification_status(event_key, kind)
        except Exception as exc:  # store down: send anyway, record later
            status = None
            store_error = type(exc).__name__
        if status == "sent":
            return {"notified": False, "kind": kind, "reason": "already notified",
                    "status": "sent", "attempts": 0}

    attempt_no = 0
    if ledger is not None and hasattr(ledger, "begin_notification"):
        try:
            attempt_no = int(ledger.begin_notification(event_key, kind))
        except Exception as exc:
            attempt_no = 0
            store_error = store_error or type(exc).__name__

    ok, detail, tries = send_with_retry(notifier, text, attempts=attempts,
                                        backoff_s=backoff_s, sleep=sleep)

    if ledger is not None and hasattr(ledger, "complete_notification"):
        try:
            ledger.complete_notification(event_key, kind, ok, detail)
        except Exception as exc:
            # The slot stays 'pending', which a later pass may resend. Losing
            # the notification outright is the worse failure.
            store_error = store_error or type(exc).__name__

    out: dict = {
        "notified": ok,
        "kind": kind,
        "detail": detail,
        "status": "sent" if ok else "failed",
        "attempts": attempt_no or tries,
        "tries": tries,
    }
    if store_error:
        out["store_error"] = store_error
    return out


def notify_result(result: PipelineResult, notifier: Notifier, *,
                  ledger=None, source: str = "",
                  attempts: int = DEFAULT_ATTEMPTS,
                  backoff_s: float = RETRY_BASE_DELAY_S,
                  sleep: Callable[[float], None] = time.sleep,
                  execution: dict | None = None) -> dict:
    """Send at most one notification per event, if the disposition warrants it.

    The slot is reserved as *pending* before the send and completed with the
    real outcome afterwards. A failed send is therefore recorded as failed and
    stays eligible for a retry; it is never recorded as a success.
    """
    kind = NOTIFY_STATUSES.get(result.status)
    text = build_notification(result, execution)
    if kind is None or text is None:
        return {"notified": False, "kind": None, "reason": "disposition is silent"}

    return notify_event(result.event_key, kind, text, notifier, ledger=ledger,
                        source=source, attempts=attempts, backoff_s=backoff_s,
                        sleep=sleep)


def _as_json(value: Any) -> Any:
    """PostgREST returns jsonb already decoded; SQLite returns a string."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def result_from_row(row: dict) -> PipelineResult | None:
    """Rebuild the pipeline result from a stored event row.

    A retry does not need the original Telegram message: the stored signal and
    intent are enough to render the same notification.
    """
    status = row.get("event_status")
    if not status:
        # A notification row without its event is an orphan; its own 'status'
        # is the notification state, not a disposition.
        candidate = row.get("status")
        status = candidate if candidate in NOTIFY_STATUSES else None
    if not status:
        return None
    return PipelineResult(
        event_key=row.get("event_key", ""),
        status=status,
        reason=row.get("event_reason") or row.get("reason") or "",
        signal=_as_json(row.get("signal_json")),
        order_intent=_as_json(row.get("intent_json")),
        notification_preview="",
    )


def lifecycle_text(row: dict, ledger: Any) -> str | None:
    """Rebuild a retryable message for an execution-lifecycle notification.

    The engine notifies under the **trade id**, not the event key, so there is
    no ``mirror_events`` row to rebuild a :class:`PipelineResult` from and
    :func:`result_from_row` returns ``None``. Without this fallback the retry
    pass skips those notifications forever, so a failed ``[FILLED]`` or
    ``[STOP MOVED]`` is silently dropped. The trade row carries what a useful
    retry needs.
    """
    trade_id = str(row.get("event_key") or "")
    if not trade_id:
        return None
    trade = None
    if ledger is not None and hasattr(ledger, "get_trade"):
        try:
            trade = ledger.get_trade(trade_id)
        except Exception:
            trade = None
    if not trade:
        return None
    kind = str(row.get("kind") or "event")
    heading = f"[{kind.upper()}] " \
              f"{str(trade.get('side') or '').upper()} " \
              f"{trade.get('symbol') or ''}".rstrip()
    stop = trade.get("current_stop") or trade.get("stop")
    lines = [heading,
             f"trade {trade_id}",
             f"state {trade.get('state')} · size {trade.get('size')} · "
             f"entry {trade.get('entry')} · stop {stop}"]
    note = str(trade.get("note") or "").strip()
    if note:
        lines.append(note)
    return "\n".join(lines)


def retry_failed_notifications(ledger: Any, notifier: Notifier, *,
                               limit: int = 20,
                               attempts: int = 2,
                               backoff_s: float = RETRY_BASE_DELAY_S,
                               sleep: Callable[[float], None] = time.sleep) -> dict:
    """Re-send notifications whose last attempt failed.

    Only rows the store still marks as failed are considered, and each one is
    re-recorded with its real outcome, so a retry cannot loop forever.
    """
    summary = {"considered": 0, "sent": 0, "failed": 0, "skipped": 0}
    if ledger is None or not hasattr(ledger, "failed_notifications"):
        return summary
    rows = ledger.failed_notifications(limit=limit) or []
    summary["considered"] = len(rows)
    for row in rows:
        detail = str(row.get("detail") or "")
        if detail and not _retryable(detail):
            # A permanent Bot API error (a 4xx other than 429) will fail again
            # for the same reason. Repeating it every cycle would bury the
            # failures that a retry could actually fix.
            summary["skipped"] += 1
            continue
        result = result_from_row(row)
        text = build_notification(result) if result is not None else None
        if text is None:
            # An execution-lifecycle notification is keyed by trade id and has
            # no event row; rebuild it from the trade rather than drop it.
            text = lifecycle_text(row, ledger)
        if text is None:
            summary["skipped"] += 1
            continue
        ok, detail, _tries = send_with_retry(notifier, text, attempts=attempts,
                                              backoff_s=backoff_s, sleep=sleep)
        try:
            ledger.complete_notification(row["event_key"], row["kind"], ok, detail)
        except Exception:
            pass
        summary["sent" if ok else "failed"] += 1
    return summary


@dataclass
class FileNotifier:
    """Write each notification to a file instead of a chat.

    A test transport, and only that. It exists because the alternative for
    proving the notification path without a BotFather token is to assert on a
    recorded list, which skips the transport, the failure handling and the
    ledger slot that decide whether a real message is sent once.

    It is refused on a hosted deployment: a process that quietly writes its
    alerts to a file on a disk that is wiped looks identical to one that sends
    them, and that is exactly the failure this whole design avoids.
    """

    path: str

    def __post_init__(self) -> None:
        if _hosted():
            raise RuntimeError(
                "MIRROR_NOTIFY_FILE is a test transport and is refused on a "
                "hosted deployment; configure TELEGRAM_BOT_TOKEN instead")

    def __repr__(self) -> str:
        return f"FileNotifier(path={self.path!r})"

    def send(self, text: str) -> tuple[bool, str]:
        try:
            with open(self.path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps({
                    "at": datetime.now(timezone.utc).isoformat(),
                    "text": text,
                }, ensure_ascii=False) + "\n")
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"
        return True, f"written to {self.path}"


def _hosted() -> bool:
    return (os.getenv("RENDER", "").strip().lower() in {"1", "true", "yes"}
            or os.getenv("MIRROR_REQUIRE_DURABLE_STORE", "").strip().lower()
            in {"1", "true", "yes"})


def notifier_from_env() -> BotFatherNotifier | None:
    """Build a notifier when both secrets exist; otherwise report the gap."""
    path = os.getenv("MIRROR_NOTIFY_FILE", "").strip()
    if path:
        return FileNotifier(path=path)
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_NOTIFY_CHAT_ID", "").strip()
    if not token or not chat_id:
        return None
    return BotFatherNotifier(token=token, chat_id=chat_id)
