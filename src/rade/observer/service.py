"""Read-only HTTP service for the mirror.

``/healthz`` (Render's health check) and the bare ``/`` are public, so a monitor
pointed at either one answers. ``/robots.txt`` is answered without touching the
service. Everything under ``/api`` requires a bearer token, because the data
includes the trader's calls and the account's paper sizing.

There is no order endpoint. Reads are the default; the only writes are
``/api/pause`` and ``/api/resume``, which flip the kill switch in the ledger and
nothing else. Every other POST is a 405.

Run locally:
    MIRROR_API_TOKEN=dev .venv/Scripts/python.exe -m rade.observer.service
"""
from __future__ import annotations

import hmac
import json
import math
import os
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from rade.execution.sizing import describe_fixed_lot
from rade.observer.mirror_pipeline import (
    DEFAULT_SIGNAL_MAX_AGE_S,
    MAX_RISK_FRACTION,
    STATUS_CONFLICT,
    STATUS_MANUAL_REVIEW,
    STATUS_PAPER_INTENT,
)
from rade.observer.store import StorageError, hosted_mode, make_ledger

REVIEW_STATUSES = [STATUS_MANUAL_REVIEW, STATUS_CONFLICT]
INTENT_STATUSES = [STATUS_PAPER_INTENT]
MAX_LIMIT = 200
DEFAULT_LIMIT = 50
#: A pause request carries a reason and a name. Anything larger is not that.
MAX_WRITE_BODY = 4096

#: Paths answerable without the bearer token. ``/healthz`` is Render's health
#: check; ``/`` exists because a monitor configured with the bare domain has
#: nowhere else to go, and a 401 there is indistinguishable from a dead service.
#: Neither reveals the channel, the account or the trader's calls.
PUBLIC_PATHS = frozenset({"/", "/healthz", "/livez"})

#: A heartbeat older than this means the listener is not ticking, even if the
#: process is still up.
DEFAULT_HEALTH_MAX_AGE_S = 90.0

#: How long after boot a missing heartbeat is still "starting" rather than
#: "dead". A monitor that pings during this window gets an honest 200.
DEFAULT_STARTUP_GRACE_S = 90.0

#: How long the intake may go without a successful fetch before it is reported
#: unhealthy.
#:
#: The heartbeat proves the loop is scheduled; it does not prove the loop is
#: receiving. Measured against a client that connected and then failed every
#: poll, the old rule answered ``healthy=True`` with zero messages received -
#: the same blind spot as the 2026-12-04 outage, from the opposite direction.
#: A quiet channel is not a failure, so the stamp is the last completed fetch,
#: not the last message.
DEFAULT_INTAKE_MAX_AGE_S = 300.0

TRUTHY = {"1", "true", "yes"}


def _configured_exit_policy(executor: Any) -> str:
    """The exit policy the engine is actually running.

    Read off the engine rather than written as a literal, so the status cannot
    name a policy the bot is not using. ``unresolved`` means no executor.
    """
    if executor is None:
        return "unresolved"
    return str(getattr(executor, "exit_policy", "unresolved"))


def _account_scope(executor: Any, spec: Any) -> str:
    """The TradeLocker environment the destination account lives on.

    A fact about the host, not a mode - but it was written as the literal
    ``"demo"``, so pointing the bot at another environment would still be
    reported as demo. Read it from the broker specification.
    """
    if executor is None or spec is None:
        return "none"
    return str(getattr(spec, "environment", "") or "unknown")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in TRUTHY


def _limit_from(query: dict[str, list[str]]) -> int:
    """The ``limit`` query parameter, clamped to a usable page size.

    An unparseable value used to raise out of the route and surface as a 500,
    which said the service was broken rather than the request. A negative value
    sliced from the end of the list, returning everything but the last few
    rows, which is not a small page.
    """
    raw = (query.get("limit") or [str(DEFAULT_LIMIT)])[0]
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_LIMIT
    return max(1, min(value, MAX_LIMIT))


def _optional_int(raw: str) -> int | None:
    """An optional integer setting, or ``None`` when it is not set.

    A value that is present but not an integer stops the service rather than
    being ignored: a destination pinned to a garbled account id is a
    configuration error, not a reason to run unpinned.
    """
    text = (raw or "").strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        raise SystemExit(
            f"an integer is required, got {text!r}") from None


def _fixed_lots() -> float | None:
    """The confirmed fixed size, or ``None`` when none is configured.

    ``None`` is not a fallback. The paper mirror can still size from equity,
    but :func:`start_executor_if_configured` refuses to start an executor
    without a fixed lot, so unset means "no execution" rather than "size it
    another way". There is no partial mode, and no fallback to the fraction if
    this number turns out to be invalid for the broker.
    """
    raw = os.getenv("MIRROR_FIXED_LOTS", "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        raise SystemExit(f"MIRROR_FIXED_LOTS={raw!r} is not a number") from None
    if not math.isfinite(value) or value <= 0:
        raise SystemExit(f"MIRROR_FIXED_LOTS={value!r} must be a finite positive "
                         "number")
    return value


def _max_trade_risk_usd() -> float | None:
    """The per-trade USD ceiling a fixed lot must stay inside.

    Deliberately has no default. A default here would be a number nobody
    verified against a real account, and it would silently become the risk
    limit. Unset means the fixed-lot rule refuses every signal and says so.
    """
    raw = os.getenv("MIRROR_MAX_TRADE_RISK_USD", "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        raise SystemExit(
            f"MIRROR_MAX_TRADE_RISK_USD={raw!r} is not a number") from None
    if not math.isfinite(value) or value <= 0:
        raise SystemExit(f"MIRROR_MAX_TRADE_RISK_USD={value!r} must be a finite "
                         "positive number")
    return value


def _contract_units() -> float | None:
    """The contract size in force, when it is set to a usable number.

    Unset or unusable returns ``None`` rather than raising: this is reported on
    the status page, and a configuration error there must not take the request
    down. The intake's own ``units_confirmed`` check is what refuses a signal.
    """
    raw = os.getenv("MIRROR_CONTRACT_UNITS_PER_LOT", "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return value


def _risk_fraction() -> float:
    """The per-trade risk fraction, capped by the pipeline's hard ceiling.

    The default is the 0.5% the whole design is built around. The environment
    can only lower it, never raise it: ``MAX_RISK_FRACTION`` is enforced again
    in the pipeline, so a typo here cannot become a larger position. A lower
    value is how a test run gets a minimum-lot position instead of a full-size
    one.
    """
    raw = os.getenv("MIRROR_RISK_FRACTION", "").strip()
    if not raw:
        return MAX_RISK_FRACTION
    try:
        value = float(raw)
    except ValueError:
        raise SystemExit(
            f"MIRROR_RISK_FRACTION={raw!r} is not a number") from None
    if not 0 < value <= MAX_RISK_FRACTION:
        raise SystemExit(
            f"MIRROR_RISK_FRACTION={value} must be in (0, {MAX_RISK_FRACTION}]")
    return value


def _trade_view(row: dict, *, full: bool = False) -> dict:
    """Shape one trade row for the dashboard.

    The view carries the broker's own state - the order and position ids, the
    size, the entry, the stop the broker holds and the targets - rather than a
    reconstruction from the signal. A dashboard that showed what the signal
    asked for instead of what the broker has would be a dashboard that lies.
    """
    plan = row.get("plan") or {}
    if isinstance(plan, str):
        try:
            plan = json.loads(plan)
        except ValueError:
            plan = {}
    targets = row.get("targets") or []
    if isinstance(targets, str):
        try:
            targets = json.loads(targets)
        except ValueError:
            targets = []

    view = {
        "trade_id": row.get("trade_id"),
        "state": row.get("state"),
        "symbol": row.get("symbol"),
        "side": row.get("side"),
        "size_lots": row.get("size"),
        "published_entry": row.get("entry"),
        "fill_price": row.get("fill_price"),
        "initial_stop": row.get("stop"),
        "current_stop": row.get("current_stop"),
        "targets": targets,
        "final_target": plan.get("final_target"),
        "ignored_targets": plan.get("ignored_targets") or [],
        "policy": plan.get("policy"),
        "legs_done": row.get("legs_done"),
        "legs_total": len(plan.get("legs") or []),
        "broker_order_id": row.get("broker_order_id"),
        "broker_position_id": row.get("broker_position_id"),
        "management_stopped": bool(row.get("management_stopped")),
        "note": row.get("note") or "",
        "message_id": row.get("message_id"),
        "revision": row.get("revision"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }
    if full:
        view["plan"] = plan
        view["event_key"] = row.get("event_key")
        view["channel"] = row.get("channel")
    return view


@dataclass
class ListenerHandle:
    """What the Telegram half of the service is doing.

    A listener that was requested but did not start is an error. The handle
    carries it so the service can refuse to come up pretending to be healthy.
    """

    expected: bool = False
    thread: Any = None
    error: str | None = None
    heartbeat_path: Path | None = None


class MirrorService:
    """Request routing and data assembly, independent of the HTTP plumbing."""

    def __init__(self, ledger: Any, *, token: str,
                 heartbeat_path: str | Path | None = None,
                 listener_expected: bool = False,
                 listener_thread: Any = None,
                 listener_error: str | None = None,
                 executor: Any = None,
                 broker_spec: Any = None,
                 execution_error: str | None = None):
        self.ledger = ledger
        self.token = token
        self.heartbeat_path = Path(heartbeat_path) if heartbeat_path else None
        self.started_at = time.time()
        self.listener_expected = bool(listener_expected)
        self.listener_thread = listener_thread
        self.listener_error = listener_error
        #: The demo execution engine, when it is wired. ``None`` means this
        #: process is the paper mirror and nothing else.
        self.executor = executor
        self.broker_spec = broker_spec
        self.execution_error = execution_error
        self.health_max_age_s = float(os.getenv("MIRROR_HEALTH_MAX_AGE_S",
                                                DEFAULT_HEALTH_MAX_AGE_S))
        self.startup_grace_s = float(os.getenv("MIRROR_STARTUP_GRACE_S",
                                                DEFAULT_STARTUP_GRACE_S))
        self.intake_max_age_s = float(os.getenv("MIRROR_INTAKE_MAX_AGE_S",
                                                DEFAULT_INTAKE_MAX_AGE_S))

    # -- helpers ----------------------------------------------------------
    def _read_heartbeat(self) -> dict | None:
        if not self.heartbeat_path or not self.heartbeat_path.exists():
            return None
        try:
            data = json.loads(self.heartbeat_path.read_text(encoding="utf-8"))
        except (ValueError, OSError) as exc:
            return {"phase": None, "unreadable": type(exc).__name__}
        return data if isinstance(data, dict) else None

    def listener_state(self) -> dict:
        """Everything a monitor needs to know about the Telegram intake.

        The heartbeat file alone is not enough: a listener thread that died
        leaves a fresh-looking file behind, so the thread's own liveness is
        checked too.
        """
        state: dict[str, Any] = {"expected": self.listener_expected}
        if self.listener_thread is not None:
            state["thread_alive"] = bool(self.listener_thread.is_alive())
        if self.listener_error:
            state["error"] = self.listener_error

        heartbeat = self._read_heartbeat()
        if heartbeat is None:
            state["known"] = False
            state["phase"] = None
            state["heartbeat_age_s"] = None
            state["stale"] = True
        else:
            age = round(time.time() - self.heartbeat_path.stat().st_mtime, 1)
            state.update(heartbeat)
            state["known"] = True
            state["heartbeat_age_s"] = age
            # A heartbeat older than the budget means the listener is not
            # ticking, even if the process is still up.
            state["stale"] = age > self.health_max_age_s

        healthy, reason = self._listener_health(state)
        state["healthy"] = healthy
        state["reason"] = reason
        return state

    def _listener_health(self, state: dict) -> tuple[bool, str]:
        if not self.listener_expected:
            return True, "listener is not enabled"
        if self.listener_error:
            return False, "listener failed to start"
        if state.get("thread_alive") is False:
            return False, "listener thread is not running"
        if not state.get("known"):
            if time.time() - self.started_at < self.startup_grace_s:
                return True, "listener is starting"
            return False, "no listener heartbeat"
        if state.get("stale"):
            return False, "listener heartbeat is stale"
        phase = state.get("phase")
        if phase == "stopped":
            return False, "listener stopped"
        if phase == "degraded":
            # The process is up but the Telegram connection is not: a reconnect
            # failed and has not succeeded again. Saying "listening" here would
            # keep the health check green through an outage.
            return False, "listener reconnect failed"
        if phase == "connecting":
            # Still working on it: not a failure, but not listening either.
            return True, "listener is connecting"

        # A ticking loop is not a receiving intake. Everything above proves the
        # thread is scheduled and connected; this proves a fetch completed. A
        # listener whose every poll raises writes a fresh beat and reports
        # "listening" for ever, which is the same green-while-dead shape as the
        # 2026-12-04 outage from the opposite direction.
        stamp = state.get("last_success_at")
        if not stamp:
            if time.time() - self.started_at < self.startup_grace_s:
                return True, "listener is starting"
            return False, "no fetch has succeeded since startup"
        try:
            at = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        except ValueError:
            return False, "the intake timestamp could not be read"
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - at).total_seconds()
        if age > self.intake_max_age_s:
            return False, (f"no successful fetch for {age:.0f}s "
                           f"(limit {self.intake_max_age_s:.0f}s)")
        return True, "listener is listening"

    def intake_limits(self) -> dict:
        """How old a signal and a quote may be before the pipeline refuses.

        Reported separately from the execution guards because they apply in
        paper mode too: refusing a stale signal is intake policy, not broker
        policy.
        """
        def number(name: str, default: str) -> float:
            try:
                return float(os.getenv(name, default))
            except (TypeError, ValueError):
                return float(default)

        # One number, taken from the pipeline's own constant, so a missing
        # environment variable cannot silently tighten the window.
        signal_age = number("MIRROR_MAX_SIGNAL_AGE_S",
                            str(DEFAULT_SIGNAL_MAX_AGE_S))
        reconnect = number("MIRROR_RECONNECT_S", "900")
        catchup = number("MIRROR_CATCHUP_EVERY_S", "15")
        # The delivery interval is whichever path actually delivers. Push is
        # unproven in this deployment, so the poll is the honest number: if the
        # only path is a poll every N seconds, N is the latency, and an interval
        # longer than the age limit means such a signal can never be copied.
        intervals = [x for x in (catchup, reconnect) if x > 0]
        delivery = min(intervals) if intervals else 0.0
        sizing = describe_fixed_lot(lots=_fixed_lots(),
                                    max_risk_usd=_max_trade_risk_usd(),
                                    contract_units=_contract_units())
        # The sizing rule is only half the answer. The pipeline refuses every
        # signal before it sizes while the contract size is unconfirmed, so a
        # service that reported only its sizing rule read as a copier whose
        # rule was fine while it could never copy anything. That is a separate
        # fact from "is the rule configured", so it is reported separately
        # rather than by overwriting ``ready``: a paper mirror sizing from
        # equity really is configured, and denying that would be the opposite
        # mistake.
        units_confirmed = (self.executor is not None
                           or _truthy(os.getenv("MIRROR_CONTRACT_UNITS_CONFIRMED")))
        intake_ready = bool(sizing["ready"]) and units_confirmed
        if not units_confirmed:
            intake_problem = ("MIRROR_CONTRACT_UNITS_CONFIRMED is not set, so the "
                              "contract size is unconfirmed and every signal is "
                              "refused before it is sized")
        else:
            intake_problem = "" if sizing["ready"] else sizing["problem"]
        # Execution has no sizing fallback: without both numbers the executor
        # refuses to start. Reporting the rule as "ready" (or as a working
        # "risk fraction" mode) while the executor is down would be the same
        # contradiction in a different place, so execution mode says why.
        execution_ready = sizing["mode"] == "fixed_lots" and bool(sizing["ready"])
        execution_problem = sizing["problem"]
        if sizing["mode"] != "fixed_lots":
            execution_problem = ("MIRROR_FIXED_LOTS is not set, so there is no "
                                 "confirmed size; the executor will not start")
        if _truthy(os.getenv("MIRROR_EXECUTE")) and not execution_ready:
            sizing = {**sizing, "ready": False, "problem": execution_problem,
                      "blocks_execution": True}
        return {
            "signal_max_age_seconds": signal_age,
            "quote_max_age_seconds": number("MIRROR_QUOTE_MAX_AGE_S", "2"),
            "reconnect_seconds": reconnect,
            "catchup_every_seconds": catchup,
            "delivery_interval_seconds": delivery,
            # Push has not been observed to arrive here, so this is the number
            # that decides whether a signal can be copied at all.
            "delivery_within_age_limit": bool(
                signal_age <= 0 or (0 < delivery <= signal_age)),
            "catchup_can_exceed_age_limit": bool(
                reconnect > 0 and signal_age > 0 and reconnect > signal_age),
            # The sizing rule in force. ``ready`` is false when the rule cannot
            # accept any signal, so a misconfiguration reads as a refusal rather
            # than as a copier that quietly never copies.
            "sizing": sizing,
            "sizing_mode": sizing["mode"],
            # The stop width the lot and ceiling admit between them. Reported
            # because a lot and a ceiling that are each plausible can together
            # refuse every signal the channel posts.
            "max_stop_distance": sizing.get("max_stop_distance"),
            # Whether a signal can actually become an intent: the sizing rule
            # being configured is not enough while the contract size is
            # unconfirmed, which is a refusal before any sizing happens.
            "units_confirmed": units_confirmed,
            "intake_ready": intake_ready,
            "intake_problem": intake_problem,
            "fixed_lot_ready": sizing["ready"],
            "fixed_lot_problem": sizing["problem"],
            # Whether the executor could start with this rule. False means the
            # service will report `executor: not started` and place nothing.
            "execution_sizing_ready": execution_ready,
            "execution_sizing_problem": execution_problem,
        }

    def config_summary(self) -> dict:
        """Presence only. Never a value, never a prefix of a value.

        ``live_trading`` is whether this process will place orders at all. It is
        deliberately separate from ``account_scope``, which names the TradeLocker
        **host** the account lives on - a funded account can sit on a broker's
        demo host, and conflating the two made a live service report itself as
        demo.
        """
        supabase = bool(os.getenv("SUPABASE_URL") and os.getenv("SUPABASE_SERVICE_ROLE_KEY"))
        executing = self.executor is not None
        return {
            "supabase": supabase,
            "durable_store": supabase or not hosted_mode(),
            "notifier": bool(os.getenv("TELEGRAM_BOT_TOKEN") and os.getenv("TELEGRAM_NOTIFY_CHAT_ID")),
            "contract_units_confirmed": _truthy(os.getenv("MIRROR_CONTRACT_UNITS_CONFIRMED")),
            # The paper mirror and the executor are different states and the
            # status says which one this process is in.
            "broker_writes": executing,
            "paper_only": not executing,
            # Which host the destination account lives on. Not a mode.
            "account_scope": _account_scope(self.executor, self.broker_spec),
            "live_trading": executing,
            # The policy actually configured on the engine. This was hardcoded
            # as "tp_ladder", which is not a policy name the engine accepts -
            # the confirmed policy was "hold_to_final" and is now
            # "trail_to_target". A status field that names a policy the bot is
            # not running is worse than no field.
            "exit_policy": _configured_exit_policy(self.executor),
            # The two switches that decide what a target-hit message does.
            # They live in render.yaml as blueprint defaults, which an existing
            # service does not inherit - on 2026-12-02 the shadow switch was in
            # the blueprint and absent from the running service, so shadow
            # recorded calls and could never resolve one. Reported from the
            # process's own environment, so the answer is the running value and
            # not what a file says it should be.
            "copy_exits": _truthy(os.getenv("MIRROR_COPY_EXITS")),
            "shadow_announcements": _truthy(os.getenv("MIRROR_SHADOW_ANNOUNCEMENTS")),
        }

    def execution_state(self) -> dict:
        """What the demo execution path is doing, for the dashboard."""
        state: dict[str, Any] = {
            "enabled": self.executor is not None,
            "account_scope": _account_scope(self.executor, self.broker_spec),
            "live_trading": self.executor is not None,
        }
        if self.execution_error:
            state["error"] = self.execution_error
        spec = self.broker_spec
        if spec is not None:
            state["broker"] = {
                "environment": spec.environment,
                "symbol": spec.symbol,
                "instrument_id": spec.instrument_id,
                "trade_route_id": spec.trade_route_id,
                "account_number": spec.account_number,
                "contract_units_per_lot": spec.contract_units_per_lot,
                "lot_step": spec.lot_step,
                "min_lot": spec.min_lot,
                "max_lot": spec.max_lot,
                "symbol_status": spec.symbol_status,
                "verified": spec.verified,
                "unconfirmed_reason": spec.unconfirmed_reason,
            }
        if self.executor is not None:
            # The guards are only meaningful when the executor runs; reporting
            # them as "active" on a paper-only service would be a lie.
            try:
                state["guards"] = self.executor.guard_state()
            except Exception as exc:
                state["guards"] = {"error": type(exc).__name__}
            try:
                state["paused"] = self.executor.pause_state()
            except Exception as exc:
                state["paused"] = {"paused": None,
                                   "reason": f"unreadable: {type(exc).__name__}"}
        else:
            state["guards"] = None
            state["paused"] = None
        return state

    def counts(self) -> dict:
        try:
            return self.ledger.counts()
        except Exception as exc:
            return {"error": type(exc).__name__}

    # -- routes -----------------------------------------------------------
    def route(self, path: str, query: dict[str, list[str]]) -> tuple[int, dict]:
        limit = _limit_from(query)
        statuses = query.get("status")

        if path == "/":
            # A monitor pointed at the bare domain must not read as DOWN. The
            # root said 401 because everything outside /healthz is
            # authenticated, and 401 is a failure to UptimeRobot - so a monitor
            # configured with the domain instead of the health path reported
            # the service dead while it was running. The root now answers, and
            # says nothing beyond "this process is up": no listener state, no
            # counts, nothing an unauthenticated caller can use.
            return 200, {"service": "rade-mirror", "status": "ok"}

        if path == "/livez":
            # Liveness only: "this process is running and can answer". It says
            # nothing about Telegram.
            #
            # It exists because /healthz is both the monitor's signal and
            # Render's health-check path, and those two want opposite answers
            # when the listener dies. On 2026-12-03 a revoked Telegram session
            # made /healthz 503, which failed Render's health check, so the
            # deploy never completed and the instance stopped being routed -
            # the read-only API and the execution path went down with the
            # listener, and the only fix (changing TELEGRAM_SESSION) needed a
            # deploy that could not finish. Liveness is now what Render asks
            # for, so a broken listener can be fixed by deploying; /healthz
            # stays honest so a monitor still shouts about it.
            return 200, {"status": "ok",
                         "uptime_s": round(time.time() - self.started_at, 1),
                         "time": _now_iso()}

        if path == "/healthz":
            listener = self.listener_state()
            healthy = bool(listener.get("healthy"))
            return (200 if healthy else 503), {
                "status": "ok" if healthy else "degraded",
                "uptime_s": round(time.time() - self.started_at, 1),
                "time": _now_iso(),
                # Only the intake's state, never the channel, the account or
                # the store. A monitor needs to know whether Telegram intake
                # works; it does not need the trader's calls.
                "listener": {
                    "expected": bool(listener.get("expected")),
                    "healthy": healthy,
                    "phase": listener.get("phase"),
                    "heartbeat_age_s": listener.get("heartbeat_age_s"),
                    "reason": listener.get("reason"),
                    # How long since a fetch actually completed, and how many
                    # deliveries each path made. "Listening" used to mean the
                    # loop was scheduled; these two numbers are what make the
                    # claim checkable from outside the process.
                    "last_success_at": listener.get("last_success_at"),
                    "delivered_push": listener.get("delivered_push"),
                    "delivered_poll": listener.get("delivered_poll"),
                    # The interval the poll is actually running at. This is the
                    # number that decides how late a signal arrives, so it is
                    # reported rather than assumed from configuration.
                    "poll_interval_s": listener.get("poll_interval_s"),
                    # What one fetch actually costs. If this is close to or
                    # above the interval, the interval is not the latency.
                    "fetch_s": listener.get("fetch_s"),
                },
            }

        if path == "/api/status":
            listener = self.listener_state()
            return 200, {
                "service": "rade-mirror",
                "paper_only": self.executor is None,
                "broker_writes": self.executor is not None,
                "account_scope": _account_scope(self.executor, self.broker_spec),
                # Whether this process places orders. Not the same question as
                # account_scope, which is the host the account lives on.
                "live_trading": self.executor is not None,
                "exit_policy": _configured_exit_policy(self.executor),
                "uptime_s": round(time.time() - self.started_at, 1),
                "time": _now_iso(),
                "counts": self.counts(),
                "listener": listener,
                "intake": self.intake_limits(),
                "execution": self.execution_state(),
                "config": self.config_summary(),
                "store": type(self.ledger).__name__,
            }

        if path == "/api/trades":
            return 200, {"trades": self._trades(limit)}

        if path.startswith("/api/trades/"):
            trade_id = path[len("/api/trades/"):].strip()
            if not trade_id:
                return 404, {"error": "not found"}
            return self._trade_detail(trade_id)

        if path == "/api/events":
            return 200, {"events": self._recent(limit, statuses)}

        if path == "/api/review":
            return 200, {"events": self._recent(limit, statuses or REVIEW_STATUSES)}

        if path == "/api/intents":
            return 200, {"events": self._recent(limit, statuses or INTENT_STATUSES)}

        return 404, {"error": "not found"}

    def route_post(self, path: str, body: dict | None) -> tuple[int, dict]:
        """The only writes this service accepts: pausing and resuming.

        A pause has to survive a restart and has to be flippable without a
        redeploy, so it cannot live in a process variable or on the ephemeral
        disk. It is a row in the store, and these two endpoints are how it is
        set. Neither can place, modify or close anything at the broker: the
        whole surface is a boolean that gates new work.
        """
        if path not in {"/api/pause", "/api/resume"}:
            return 405, {"error": "read-only service; only /api/pause and "
                                  "/api/resume accept writes"}
        if self.executor is None:
            return 409, {"error": "the execution path is not running, so there "
                                  "is nothing to pause"}

        payload = body or {}
        reason = str(payload.get("reason") or "").strip()
        changed_by = str(payload.get("by") or "api").strip()[:64]

        if path == "/api/pause":
            if not reason:
                return 400, {"error": "a reason is required to pause execution"}
            try:
                state = self.executor.pause(reason=reason, changed_by=changed_by)
            except Exception as exc:
                return 500, {"error": "the pause switch could not be written",
                             "detail": type(exc).__name__}
            return 200, {"paused": state}

        try:
            state = self.executor.resume(reason=reason or "resumed by an operator",
                                         changed_by=changed_by)
        except Exception as exc:
            return 500, {"error": "the pause switch could not be written",
                         "detail": type(exc).__name__}
        return 200, {"paused": state}

    def _recent(self, limit: int, statuses: list[str] | None) -> list[dict]:
        if not hasattr(self.ledger, "recent"):
            return []
        try:
            return self.ledger.recent(limit=limit, statuses=statuses)
        except Exception as exc:
            return [{"error": type(exc).__name__, "detail": str(exc)[:200]}]

    # -- trades -----------------------------------------------------------
    #
    # These read the trade rows the execution engine writes. Nothing here can
    # change a trade: the service is still read-only.

    def _trades(self, limit: int) -> list[dict]:
        if not hasattr(self.ledger, "list_trades"):
            return []
        try:
            rows = self.ledger.list_trades()
        except Exception as exc:
            return [{"error": type(exc).__name__, "detail": str(exc)[:200]}]
        # Newest first, so the dashboard shows the live trade at the top.
        rows = sorted(rows, key=lambda row: str(row.get("created_at") or ""), reverse=True)
        return [_trade_view(row) for row in rows[:limit]]

    def _trade_detail(self, trade_id: str) -> tuple[int, dict]:
        if not hasattr(self.ledger, "get_trade"):
            return 404, {"error": "not found"}
        try:
            row = self.ledger.get_trade(trade_id)
        except Exception as exc:
            return 500, {"error": "internal error", "detail": type(exc).__name__}
        if row is None:
            return 404, {"error": "not found"}
        transitions = []
        if hasattr(self.ledger, "transitions"):
            try:
                transitions = [
                    {
                        "stage": item.get("stage"),
                        "status": item.get("status"),
                        "detail": item.get("detail"),
                        "broker_order_id": item.get("broker_order_id"),
                        "broker_position_id": item.get("broker_position_id"),
                        "created_at": item.get("created_at"),
                    }
                    for item in self.ledger.transitions(trade_id)
                ]
            except Exception as exc:
                transitions = [{"error": type(exc).__name__}]
        return 200, {"trade": _trade_view(row, full=True), "transitions": transitions}


def make_handler(service: MirrorService, *, log: Any = None):
    class Handler(BaseHTTPRequestHandler):
        server_version = "rade-mirror"
        sys_version = ""

        def log_message(self, fmt: str, *args) -> None:  # noqa: A003
            # Default logging includes the request line; that is fine, but the
            # path can carry a query string. Strip it.
            if log is None:
                return
            path = (args[0] if args else "").split("?")[0] if args else ""
            log(f"{self.command} {path} {args[1] if len(args) > 1 else ''}".strip())

        def _send(self, code: int, payload: dict) -> None:
            body = json.dumps(payload, default=str).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _authorised(self) -> bool:
            if not service.token:
                return False
            header = self.headers.get("Authorization", "")
            if not header.startswith("Bearer "):
                return False
            supplied = header[7:].strip()
            # Constant time. A plain == short-circuits on the first differing
            # character, so the response time leaks the token one byte at a
            # time; the web tier already uses timingSafeEqual for the same
            # reason.
            return hmac.compare_digest(supplied, service.token)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            query = parse_qs(parsed.query)

            if path == "/robots.txt":
                body = b"User-agent: *\nDisallow: /\n"
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path not in PUBLIC_PATHS and not self._authorised():
                self._send(401, {"error": "unauthorised"})
                return

            try:
                code, payload = service.route(path, query)
            except Exception as exc:  # never leak a traceback to a client
                code, payload = 500, {"error": "internal error",
                                      "detail": type(exc).__name__}
            self._send(code, payload)

        def _content_length(self) -> int:
            try:
                return max(0, int(self.headers.get("Content-Length") or 0))
            except ValueError:
                return 0

        def _discard_body(self, limit: int | None = None) -> None:
            """Consume an unread request body before sending a short response.

            Answering 401/405 while the client is still sending the body makes
            Windows abort the connection with a reset before the response is
            read. The body is still never *parsed* before authorisation; it is
            only drained off the socket, up to a hard cap.
            """
            remaining = self._content_length() if limit is None else limit
            while remaining > 0:
                chunk = self.rfile.read(min(65536, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)

        def _reject_write(self) -> None:
            self._discard_body()
            self.close_connection = True
            self._send(405, {"error": "read-only service; no write endpoints"})

        def do_POST(self) -> None:  # noqa: N802
            """Pause and resume only. Everything else stays 405.

            The body is bounded and consumed before any response, so an early
            refusal cannot reset the socket under the client. It is parsed as
            JSON only after authorisation; a malformed body is a 400 rather
            than an exception. Authorisation uses the same bearer token as the
            read routes.
            """
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"

            length = self._content_length()
            if length > MAX_WRITE_BODY:
                self._discard_body(MAX_WRITE_BODY)
                self.close_connection = True
                self._send(413, {"error": "body too large"})
                return
            raw = self.rfile.read(length) if length > 0 else b""

            if not self._authorised():
                self.close_connection = True
                self._send(401, {"error": "unauthorised"})
                return
            if path not in {"/api/pause", "/api/resume"}:
                # The body has already been read above; do not call the
                # draining variant, which would wait for bytes that are gone.
                self.close_connection = True
                self._send(405, {"error": "read-only service; no write endpoints"})
                return

            body: dict = {}
            if raw:
                try:
                    body = json.loads(raw.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    self._send(400, {"error": "the body must be a JSON object"})
                    return
                if not isinstance(body, dict):
                    self._send(400, {"error": "the body must be a JSON object"})
                    return

            try:
                code, payload = service.route_post(path, body)
            except Exception as exc:  # never leak a traceback to a client
                code, payload = 500, {"error": "internal error",
                                      "detail": type(exc).__name__}
            self._send(code, payload)

        def do_HEAD(self) -> None:  # noqa: N802
            """HEAD requests work the same as GET but only return headers.
            
            This is what UptimeRobot free tier uses. The base handler
            automatically calls do_GET and strips the body, but we define
            this explicitly to ensure HEAD requests are properly logged
            and counted as activity to keep Render awake.
            """
            self.do_GET()

        do_PUT = do_PATCH = do_DELETE = _reject_write  # noqa: N815

    return Handler


def _classify_announcements(copy_exits: bool, shadow_announcements: bool) -> bool:
    """Whether target-hit messages get the exit_announcement disposition.

    The two switches are deliberately separate. Shadow mode can observe and
    measure the announcements while the executor still refuses to act on them;
    otherwise there is no way to validate the source before trusting it with
    live closes. Classification is safe once migrations 0008/0009 are applied.
    """
    return bool(copy_exits or shadow_announcements)


def start_listener_if_configured(ledger: Any, log: Any = print,
                                 executor: Any = None) -> ListenerHandle:
    """Start the Telegram listener beside the API when MIRROR_RUN_LISTENER=1.

    The handle says what happened. A listener that was requested but did not
    start is an error, not a quiet degradation: the caller refuses to serve a
    health check that claims the mirror is running when it is not.
    """
    if not _truthy(os.getenv("MIRROR_RUN_LISTENER")):
        return ListenerHandle(expected=False)

    from rade.observer.shadow import ShadowObserver, shadow_summary

    heartbeat = Path(os.getenv("MIRROR_HEARTBEAT", "data/mirror_listener.heartbeat.json"))
    handle = ListenerHandle(expected=True, heartbeat_path=heartbeat)

    equity_raw = os.getenv("MIRROR_EQUITY", "").strip()
    units_raw = os.getenv("MIRROR_CONTRACT_UNITS_PER_LOT", "").strip()
    confirmed = _truthy(os.getenv("MIRROR_CONTRACT_UNITS_CONFIRMED"))

    # The sizing inputs are required only when sizing is possible. While the
    # contract size is unconfirmed the listener still starts and records every
    # message as blocked, which is worth more than refusing to start and
    # archiving nothing at all.
    if confirmed and not units_raw:
        handle.error = ("MIRROR_CONTRACT_UNITS_PER_LOT is required once the "
                        "contract size is confirmed; it is never guessed")
    elif confirmed and not equity_raw and executor is None:
        # With the execution path running the equity is the broker's, so the
        # configured value is not required and is not used.
        handle.error = ("MIRROR_EQUITY is required once the contract size is "
                        "confirmed; it is never guessed")
    if handle.error:
        log(f"listener not started: {handle.error}")
        return handle

    # Validate the start point before the thread exists, so a bad value is a
    # startup failure with a readable reason rather than a thread that dies
    # silently a second later. The runtime refuses it too.
    start_at = os.getenv("MIRROR_START_AT", "latest").strip()
    if start_at.lower() not in {"latest", "now", "", "history", "all"}:
        try:
            usable = int(start_at) > 0
        except ValueError:
            usable = False
        if not usable:
            handle.error = (f"MIRROR_START_AT={start_at!r} is not usable; it must be "
                            "'latest', 'history' or a positive message id")
            log(f"listener not started: {handle.error}")
            return handle

    try:
        from rade.config.settings import get_settings
        from rade.ingestion.telegram.client import make_client
        from rade.observer.listener import MirrorListener, MirrorState, start_listener_thread
        from rade.observer.mirror_pipeline import InstrumentSpec, MarketQuote, RiskConfig
        from rade.observer.notify import notifier_from_env
        from rade.observer.quotes import tradelocker_quote_provider

        settings = get_settings()
        channel = os.getenv("MIRROR_CHANNEL") or settings.telegram_channel
        quote_provider = None
        if executor is not None and getattr(executor, "broker", None) is not None:
            # One client, one session: the listener asks the execution
            # gateway for the quote so the price a signal is sized against is
            # the same price the order will be sent into.
            gateway = executor.broker

            def _gateway_quote() -> MarketQuote:
                current = gateway.quote()
                return MarketQuote(current.bid, current.ask, current.quoted_at)

            quote_provider = _gateway_quote
        elif os.getenv("MIRROR_QUOTE_PROVIDER", "none").strip() == "tradelocker":
            quote_provider = tradelocker_quote_provider()

        # The contract size is only used when a human has confirmed it. Until
        # then every signal is blocked instead of sized from a number nobody
        # has checked.
        units = float(units_raw) if units_raw else 0.0
        equity = float(equity_raw) if equity_raw else 0.0
        if not confirmed:
            log("MIRROR_CONTRACT_UNITS_CONFIRMED is not set: signals will be "
                "recorded as blocked, not sized")

        # With the execution path running, the lot step, the minimum and the
        # maximum come from the broker rather than from literals in this file.
        # A hardcoded step cannot notice that the broker changed it.
        equity_provider = None
        if executor is not None and getattr(executor, "broker", None) is not None:
            broker_spec = executor.broker.spec()
            instrument = InstrumentSpec(
                broker_spec.symbol,
                broker_spec.contract_units_per_lot,
                broker_spec.lot_step,
                broker_spec.min_lot,
                broker_spec.max_lot,
                units_confirmed=broker_spec.verified,
            )

            # The equity a new trade is sized against is read from the broker
            # for every signal. Reading it once at startup meant a process up
            # for days sized against a balance that no longer existed, which
            # silently changes the risk actually taken.
            def _live_equity() -> float:
                return float(executor.broker.equity())

            equity_provider = _live_equity
            try:
                equity = _live_equity()
                log(f"sizing equity from the broker at startup: {equity:.2f} "
                    "(re-read for every signal)")
            except Exception as exc:
                equity = 0.0
                log(f"could not read the account equity: {type(exc).__name__}; "
                    "signals will be blocked at sizing time")
        else:
            instrument = InstrumentSpec("XAUUSD", units, 0.01, 0.01, 50.0,
                                        units_confirmed=confirmed)

        # Report the sizing rule at boot. A rule that can accept no signal is
        # otherwise silent until the first one arrives, which on a deployment
        # can be days - and it would look exactly like a channel that had gone
        # quiet.
        sizing = describe_fixed_lot(lots=_fixed_lots(),
                                    max_risk_usd=_max_trade_risk_usd(),
                                    contract_units=_contract_units(),
                                    min_lot=instrument.min_lot)
        if sizing["mode"] == "fixed_lots":
            if sizing["ready"]:
                widest = sizing.get("widest_stop_distance")
                at_cap = sizing.get("max_stop_distance")
                log(f"sizing: up to {sizing['fixed_lots']:g} lot, per-trade "
                    f"ceiling ${sizing['max_trade_risk_usd']:.2f}"
                    + (f"; a stop up to {widest:.2f} pts is fitted down to fit, "
                       f"beyond that it is refused" if widest else "")
                    + (f" ({at_cap:.2f} pts at the full size)" if at_cap else ""))
            else:
                log(f"SIZING NOT READY: {sizing['problem']}")
        else:
            log("sizing: risk fraction "
                f"{_risk_fraction():.4%} of equity (fixed lot not configured)")

        # Shadow measurement is independent of MIRROR_EXECUTE: it runs beside
        # live copying so the decision to trust this source is made on real
        # fills, not on the archive's already-won trades.
        copy_exits = _truthy(os.getenv("MIRROR_COPY_EXITS", "0"))
        shadow_announcements = _truthy(os.getenv("MIRROR_SHADOW_ANNOUNCEMENTS", "0"))
        shadow = None
        if _truthy(os.getenv("MIRROR_SHADOW", "1")):
            shadow = ShadowObserver(
                ledger, log=log,
                tolerance_pips=float(os.getenv("MIRROR_ANNOUNCEMENT_TOLERANCE_PIPS", "2")))
            week = shadow_summary(ledger, days=7)
            capture = week.get("capture_ratio")
            log(f"shadow observer: {week.get('resolved', 0)}/{week.get('calls', 0)} "
                f"calls resolved; capture "
                f"{f'{capture:.0%}' if capture is not None else 'n/a'}; verdict "
                f"{week.get('decision', 'unreadable')}")

        listener = MirrorListener(
            channel=channel,
            ledger=ledger,
            instrument=instrument,
            risk=RiskConfig(equity, _risk_fraction(),
                            float(os.getenv("MIRROR_QUOTE_MAX_AGE_S", "2")),
                            equity_provider=equity_provider,
                            signal_max_age_seconds=float(
                                os.getenv("MIRROR_MAX_SIGNAL_AGE_S",
                                          str(DEFAULT_SIGNAL_MAX_AGE_S))),
                            fixed_lots=_fixed_lots(),
                            max_trade_risk_usd=_max_trade_risk_usd()),
            notifier=notifier_from_env(),
            quote_provider=quote_provider,
            state=MirrorState(os.getenv("MIRROR_STATE", "data/mirror_state.json")),
            log=log,
            executor=executor,
            shadow=shadow,
            # Classification can be on for shadow measurement while the
            # executor stays off. Both paths need migrations 0008/0009 first.
            copy_exits=_classify_announcements(copy_exits, shadow_announcements),
        )
        handle.thread = start_listener_thread(
            client_factory=make_client,
            listener=listener,
            channel=channel,
            reconnect_every=float(os.getenv("MIRROR_RECONNECT_S", "900")),
            heartbeat_path=heartbeat,
            log=log,
            start_at=start_at,
            allow_history_import=_truthy(os.getenv("MIRROR_ALLOW_HISTORY_IMPORT")),
            notify_retry_every=float(os.getenv("MIRROR_NOTIFY_RETRY_S", "300")),
            catchup_every=float(os.getenv("MIRROR_CATCHUP_EVERY_S", "15")),
            # A Telegram call that never answers used to park the intake for
            # ever. The deadline makes it raise; the watchdog replaces a thread
            # that is wedged somewhere the deadline does not reach.
            rpc_timeout=float(os.getenv("MIRROR_RPC_TIMEOUT_S", "90")),
            watchdog_every=float(os.getenv("MIRROR_LISTENER_WATCHDOG_S", "30")),
            stale_after=float(os.getenv("MIRROR_LISTENER_STALE_S", "180")),
        )
    except Exception as exc:
        handle.error = f"{type(exc).__name__}: {exc}"
        log(f"listener not started: {handle.error}")
    return handle


def start_executor_if_configured(ledger: Any, log: Any = print) -> "ExecutorHandle":
    """Start the demo execution path when MIRROR_EXECUTE=1.

    Four things happen in this order, and the order is the point:

    1. The broker specification is resolved and **verified**. An unconfirmed
       contract size stops the executor here: the service says why instead of
       starting something that would block every signal.
    2. The size rule is required. Without ``MIRROR_FIXED_LOTS`` and
       ``MIRROR_MAX_TRADE_RISK_USD`` the executor does not start, because the
       only alternative is sizing from equity - which is not the confirmed rule.
    3. The trades in the store are reconciled against the broker *before* the
       listener is allowed to act. A restart therefore adopts what the broker
       already has instead of placing a second order.
    4. Only then does the management loop start.
    """
    handle = ExecutorHandle()
    if not _truthy(os.getenv("MIRROR_EXECUTE")):
        return handle

    try:
        from rade.execution.engine import ExecutionEngine
        from rade.execution.gateway import tradelocker_gateway_from_env
        from rade.execution.guards import RiskLimits
        from rade.execution.ladder import POLICY_TRAIL_PROFIT
        from rade.observer.notify import notifier_from_env

        confirmed = _truthy(os.getenv("MIRROR_CONTRACT_UNITS_CONFIRMED"))
        units_raw = os.getenv("MIRROR_CONTRACT_UNITS_PER_LOT", "").strip()
        confirmed_units = float(units_raw) if (confirmed and units_raw) else None

        # The destination must be pinned. An unset pin is the same fail-open
        # class as an unset ceiling: the copier would run against whatever
        # account the credentials resolve to, which is not a risk a
        # configuration should be allowed to take by omission.
        dest_server = os.getenv("MIRROR_DESTINATION_SERVER", "").strip()
        dest_account = _optional_int(os.getenv("MIRROR_DESTINATION_ACCOUNT_ID", ""))
        # ``0`` parses as an integer and is not ``None``, so a literal 0 would
        # pass this check and then skip the account comparison in
        # ``assert_destination`` (which treats a falsy pin as unset). A pin that
        # is not a real account id is not a pin.
        if not dest_server or dest_account is None or dest_account <= 0:
            handle.error = (
                "the destination is not pinned: MIRROR_DESTINATION_SERVER and "
                "MIRROR_DESTINATION_ACCOUNT_ID must both be set; the executor "
                "does not start")
            log(f"executor not started: {handle.error}")
            return handle

        gateway = tradelocker_gateway_from_env(
            confirmed_contract_units=confirmed_units,
            expected_server=dest_server,
            expected_account_id=dest_account,
            log=log)
        handle.spec = gateway.spec()
        if not handle.spec.verified:
            handle.error = (
                "the broker specification is not verified: "
                f"{handle.spec.unconfirmed_reason}")
            log(f"executor not started: {handle.error}")
            return handle

        # No size rule, no executor. Unset used to fall through to risk-fraction
        # sizing, which is the opposite of "exactly 0.03 lots or refuse": the
        # copier would size each order from equity instead of declining. An
        # unset ceiling is refused for the same reason - a fixed lot without one
        # is a size, not a limit, and a copier that refuses every signal while
        # reporting itself healthy is the failure mode this is meant to avoid.
        fixed_lots = _fixed_lots()
        max_trade_risk_usd = _max_trade_risk_usd()
        if fixed_lots is None:
            handle.error = ("MIRROR_FIXED_LOTS is not set, so there is no "
                            "confirmed size; the executor does not start rather "
                            "than falling back to risk-fraction sizing")
            log(f"executor not started: {handle.error}")
            return handle
        if max_trade_risk_usd is None:
            handle.error = ("MIRROR_MAX_TRADE_RISK_USD is not set, so the fixed "
                            "lot has no ceiling and no order could be accepted; "
                            "the executor does not start")
            log(f"executor not started: {handle.error}")
            return handle

        engine = ExecutionEngine(
            broker=gateway,
            ledger=ledger,
            notifier=notifier_from_env(),
            log=log,
            manage_every_s=float(os.getenv("MIRROR_MANAGE_EVERY_S", "5")),
            fill_timeout_s=float(os.getenv("MIRROR_FILL_TIMEOUT_S", "300")),
            # How long a breakeven move may wait for room before it is armed one
            # spread behind the fill. Waiting for ever is not protection: the
            # trade would ride to the final target on its original stop, a full
            # 1R away, for as long as the spread stayed wide.
            stop_wait_s=float(os.getenv("MIRROR_STOP_WAIT_S", "600")),
            # The smallest reward:risk a new entry may have, measured from the
            # price we would pay to the FINAL target. 0.4 is the break-even of
            # the measured distribution: 80 % of calls reach the first target,
            # 20 % never do, and the ones that get there keep a median of about
            # half the move under the trailing stop. Set it to 0 to switch the
            # gate off, which is a decision rather than a default.
            min_entry_r=float(os.getenv("MIRROR_MIN_ENTRY_R", "0.4")),
            limits=RiskLimits.from_env(),
            duplicate_window_s=float(os.getenv("MIRROR_DUPLICATE_WINDOW_S", "900")),
            # The engine applies the same size rule to the order it is about to
            # send. Both numbers are required by the engine, so this is also
            # where an unconfigured size stops the executor from starting.
            fixed_lots=fixed_lots,
            max_trade_risk_usd=max_trade_risk_usd,
            exit_policy=os.getenv("MIRROR_EXIT_POLICY", POLICY_TRAIL_PROFIT),
            # The trailing stop. 0.3R in profit is where it starts; the stop
            # then sits 0.3R behind the best price. Measured, not preferred -
            # scripts/measure_trailing_stops.py re-derives both numbers from
            # the broker's bars under three intrabar path assumptions.
            trail_engage_r=float(os.getenv("MIRROR_TRAIL_ENGAGE_R", "0.3")),
            trail_distance_r=float(os.getenv("MIRROR_TRAIL_DISTANCE_R", "0.3")),
            # Phase 2: the trader's target-hit messages are management events.
            # Fail-safe default: absence means OFF. The feature also needs
            # migrations 0008/0009 applied; the deployment sets this
            # explicitly while shadow mode validates the announcements.
            copy_exits=_truthy(os.getenv("MIRROR_COPY_EXITS", "0")),
            announcement_tolerance_pips=float(
                os.getenv("MIRROR_ANNOUNCEMENT_TOLERANCE_PIPS", "2")),
        )
        log(f"pre-trade limits: {engine.limits.describe()}")
        # Stated at boot for the same reason the limits are: the floor is a
        # decision, and an environment variable that never arrived is invisible
        # unless the running process says which value it is enforcing.
        if engine.min_entry_r > 0:
            log(f"entry floor: r >= {engine.min_entry_r:.2f} from the price we "
                "pay to the final target, or the entry is refused")
        else:
            log("WARNING: the entry floor is OFF (MIRROR_MIN_ENTRY_R=0), so a "
                "call whose move has already happened is still copied")
        if engine.limits.describe()["disabled"]:
            log("WARNING: these pre-trade checks are switched off by "
                f"configuration: {engine.limits.describe()['disabled']}")
        preflight = engine.guard_preflight()
        if preflight["readable"]:
            control = preflight.get("control") or {}
            log(f"pre-trade state readable: equity {preflight.get('equity')}; "
                f"risk state {preflight.get('risk_state') or 'empty'}; "
                f"paused {bool(control.get('paused'))} "
                f"({control.get('reason') or 'never set'})")
        else:
            # Fail closed is right, but silent is not: without this line a
            # missing migration looks like a copier that never sees a signal.
            log("WARNING: the pre-trade guards cannot read what they need, so "
                "every new order will be refused: "
                + "; ".join(preflight["problems"]))
        log(f"execution reconciliation on startup: {engine.reconcile()}")
        handle.executor = engine
        handle.stop_event = threading.Event()
        handle.thread = threading.Thread(
            target=_management_loop,
            args=(engine, handle.stop_event, log, engine.manage_every_s),
            name="rade-execution-manager",
            daemon=True,
        )
        handle.thread.start()
        log("demo execution path started; account scope is demo only")
    except Exception as exc:
        handle.error = f"{type(exc).__name__}: {exc}"
        log(f"executor not started: {handle.error}")
    return handle


@dataclass
class ExecutorHandle:
    """What the execution half of the service is doing."""

    executor: Any = None
    spec: Any = None
    error: str | None = None
    thread: Any = None
    stop_event: Any = None


def _management_loop(engine: Any, stop_event: Any, log: Any, interval_s: float) -> None:
    """Manage open trades on a timer until the process stops."""
    while not stop_event.wait(max(1.0, float(interval_s))):
        try:
            summary = engine.manage()
        except Exception as exc:
            log(f"management pass failed: {type(exc).__name__}: {exc}")
            continue
        if summary.get("closed") or summary.get("partial") or summary.get("errors"):
            log(f"management: {summary}")


def send_startup_report(service: "MirrorService", notifier: Any, log: Any) -> None:
    """Tell the operator, on the phone, what this process is and is not doing.

    A service that boots silently and a service that is broken look the same
    from the outside. This message exists so the first thing the operator knows
    is the state, including which safety controls are switched off.
    """
    cfg = service.config_summary()
    ex = service.execution_state()
    listener = service.listener_state()

    lines = ["RADE BOT - STARTUP"]
    lines.append("mode: EXECUTING ORDERS" if cfg["broker_writes"]
                 else "mode: PAPER (no orders)")

    spec = ex.get("broker")
    if spec:
        state = "CONFIRMED" if spec.get("verified") else "UNCONFIRMED"
        # The number the broker reported is not always resolvable: the account
        # list carries an id and the number is filled in at login, so a failed
        # resolution used to print as a bare "account 0" - or, worse, as
        # whatever placeholder the SDK happened to hold, presented as fact.
        # Say which is which, and show the pin the operator actually set.
        number = spec.get("account_number") or 0
        pinned = (os.getenv("MIRROR_DESTINATION_ACCOUNT_ID") or "").strip()
        if number:
            account = f"account {number}"
        elif pinned:
            account = f"account id {pinned} (number not resolved)"
        else:
            account = "account unknown"
        lines.append(
            f"destination: {spec.get('environment')} {account} "
            f"contract {spec.get('contract_units_per_lot'):g}/lot {state}")
        if not spec.get("verified") and spec.get("unconfirmed_reason"):
            lines.append(f"  not verified: {spec['unconfirmed_reason']}")
    else:
        lines.append("destination: none (paper mirror)")

    lines.append(f"listener: {listener.get('phase') or 'unknown'} "
                 f"(heartbeat {listener.get('heartbeat_age_s')}s)")
    lines.append(f"channel: {os.getenv('MIRROR_CHANNEL') or os.getenv('TELEGRAM_CHANNEL') or 'unset'}")

    def guard(name: str, label: str, unit: str = "") -> str:
        raw = (os.getenv(name) or "").strip()
        try:
            off = not raw or float(raw) == 0.0
        except ValueError:
            off = True
        return f"{label} {'DISABLED' if off else raw + unit}"

    lines.append("guards: " + " | ".join([
        guard("MIRROR_MAX_OPEN_POSITIONS", "max positions"),
        guard("MIRROR_DAILY_LOSS_FRACTION", "daily loss"),
        guard("MIRROR_MAX_DRAWDOWN_FRACTION", "max drawdown"),
        guard("MIRROR_MAX_SPREAD", "max spread"),
        guard("MIRROR_MAX_SLIPPAGE", "max slippage"),
    ]))
    paused = ex.get("paused") or {}
    lines.append(f"pause switch: {'PAUSED' if paused.get('paused') else 'armed'}")
    lines.append(f"store: {'Supabase' if cfg['supabase'] else 'LOCAL SQLITE'}")
    lines.append(f"ceiling: ${os.getenv('MIRROR_MAX_TRADE_RISK_USD') or 'unset'} | "
                 f"lots: {os.getenv('MIRROR_FIXED_LOTS') or 'unset'}")

    ok, detail = notifier.send("\n".join(lines))
    log(f"startup report sent: {ok} {detail or ''}".strip())


def main(argv: list[str] | None = None) -> int:
    port = int(os.getenv("PORT", "8000"))
    token = os.getenv("MIRROR_API_TOKEN", "").strip()
    heartbeat = os.getenv("MIRROR_HEARTBEAT", "data/mirror_listener.heartbeat.json")

    if not token:
        print("MIRROR_API_TOKEN is not set; refusing to start a data endpoint without auth",
              file=sys.stderr)
        return 2

    try:
        ledger = make_ledger()
    except StorageError as exc:
        # A hosted deployment without a durable store would silently write to
        # a disk that is wiped on every restart. Refuse instead.
        print(str(exc), file=sys.stderr)
        return 3

    # The execution path is started *before* the listener, so that a restart
    # reconciles against the broker before a new signal can act on anything.
    execution = start_executor_if_configured(ledger)
    if _truthy(os.getenv("MIRROR_EXECUTE")) and execution.error:
        print(f"execution was requested but did not start: {execution.error}",
              file=sys.stderr)
        return 3

    handle = start_listener_if_configured(ledger, executor=execution.executor)
    if handle.expected and handle.error:
        print(f"the listener was requested but did not start: {handle.error}",
              file=sys.stderr)
        return 3

    service = MirrorService(ledger, token=token, heartbeat_path=heartbeat,
                             listener_expected=handle.expected,
                             listener_thread=handle.thread,
                             listener_error=handle.error,
                             executor=execution.executor,
                             broker_spec=execution.spec,
                             execution_error=execution.error)

    # Loud startup: the operator learns what this process is from the phone,
    # not from a log they have to go and read.
    from rade.observer.notify import notifier_from_env
    notifier = notifier_from_env()
    if notifier is None:
        print("WARNING: notifications are not configured "
              "(TELEGRAM_BOT_TOKEN / TELEGRAM_NOTIFY_CHAT_ID); "
              "the bot will be silent", file=sys.stderr, flush=True)
    else:
        try:
            send_startup_report(service, notifier, lambda line: print(line, flush=True))
        except Exception as exc:
            print(f"startup report failed: {type(exc).__name__}: {exc}",
                  file=sys.stderr, flush=True)

    # An honest /healthz that nobody is watching is still silence. On
    # 2026-12-04 the intake stopped receiving and the operator learned about it
    # seventeen hours later; this is the thread that would have said so, from
    # inside the process that was still alive to notice.
    alerter = None
    if notifier is not None and handle.expected:
        try:
            from rade.observer.intake_alert import start_intake_alert
            alerter = start_intake_alert(service, notifier,
                                         log=lambda line: print(line, flush=True))
        except Exception as exc:
            print(f"the intake alerter did not start: {type(exc).__name__}: {exc}",
                  file=sys.stderr, flush=True)

    handler = make_handler(service, log=lambda line: print(line, flush=True))
    intake = service.intake_limits()
    print(f"intake limits: {intake}", flush=True)
    if not intake["delivery_within_age_limit"]:
        # Not fatal, because the guard still refuses rather than copying
        # something old - but a deployment in this state does not copy late
        # signals, it copies nothing, and the symptom is silence. Live push is
        # not assumed: no push has been observed to arrive here.
        print("WARNING: the delivery interval "
              f"({intake['delivery_interval_seconds']:.0f}s) is not inside "
              f"MIRROR_MAX_SIGNAL_AGE_S ({intake['signal_max_age_seconds']:.0f}s). "
              "If live push does not arrive, every signal will be stale by the "
              "time it is fetched, and nothing will be copied", flush=True)
    if intake["catchup_can_exceed_age_limit"]:
        print("WARNING: MIRROR_RECONNECT_S "
              f"({intake['reconnect_seconds']:.0f}s) is longer than "
              f"MIRROR_MAX_SIGNAL_AGE_S ({intake['signal_max_age_seconds']:.0f}s); "
              "a reconnect-only catch-up would always be refused as stale, which "
              "is why MIRROR_CATCHUP_EVERY_S exists", flush=True)
    httpd = ThreadingHTTPServer(("0.0.0.0", port), handler)
    # The HTTP API is read-only, but the process is not: the execution path
    # places and manages broker orders. Saying "read-only" here contradicted
    # the line a few logs earlier that announced the execution path starting,
    # and a boot log that contradicts itself is worse than no boot log.
    print(f"listening on :{port}; http api is read-only; "
          f"execution path {'active' if service.executor is not None else 'absent'}; "
          f"store={type(service.ledger).__name__}", flush=True)

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        # Stop alerting before the process goes: a shutdown is not an outage,
        # and a restarting deploy should not page the operator.
        if alerter is not None:
            alerter.stop()
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
