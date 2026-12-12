"""The execution engine: turns a validated signal into a managed demo trade.

The engine is written against the :class:`rade.execution.broker.Broker`
contract, not against TradeLocker, so it can be driven by a double in tests
and only then by the demo account.

The rules it enforces, each of which exists because the opposite behaviour
would be invisible:

* **Never resubmit.** Before an order is sent, the engine asks the broker
  whether an order with this trade's correlation tag already exists. A
  restart, a retry, or a duplicate delivery therefore reconciles instead of
  placing a second order.
* **"Copied" is never said before the broker confirms.** A trade passes
  through submitted → accepted → filled, and only the last of those means the
  position exists.
* **The broker-side stop and final target are attached at entry**, so a
  monitoring outage cannot leave the position naked.
* **A stop only moves in the risk-reducing direction**, and every move is
  verified against the broker before it is recorded as applied.
* **An unconfirmed broker specification blocks the order.** No size is
  computed from a value nobody checked.
"""
from __future__ import annotations

import json
import math
import statistics
import threading
from collections import deque
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Callable, Protocol

from rade.execution.broker import (
    Broker,
    BrokerError,
    BrokerPosition,
    BrokerRateLimited,
    BrokerRefused,
    BrokerSpec,
    OrderAck,
    quote_problem,
)
from rade.execution.guards import (
    GuardVerdict,
    RiskLimits,
    RiskSnapshot,
    RiskState,
    adverse_drift,
    daily_loss_floor,
    evaluate as evaluate_guards,
    utc_day,
)
from rade.execution.ladder import (
    ACTION_BROKER_TARGET,
    ACTION_CLOSE,
    ACTION_STOP_MOVE,
    POLICY_HOLD_TO_FINAL,
    POLICY_LADDER,
    POLICY_TRAIL_PROFIT,
    POLICY_TRAIL_TO_TARGET,
    STOP_NONE,
    ExitLeg,
    ExitPlan,
    LadderError,
    build_exit_plan,
    stop_move_is_risk_reducing,
    target_reached,
)
from rade.execution.sizing import (
    LotSpec,
    check_broker_lot,
    check_fixed_lot,
)
from rade.observer.mirror_pipeline import (
    PIPS_PER_POINT,
    STATUS_EXIT_ANNOUNCEMENT,
    STATUS_MANUAL_REVIEW,
    STATUS_PAPER_INTENT,
    MessageEnvelope,
    PipelineResult,
    as_utc,
    event_key,
    text_hash,
)

#: How many spread readings the stop buffer's floor is taken over. Twenty
#: management passes is a little over a minute and a half at the default rate.
SPREAD_SAMPLES = 20

#: How often a throttled broker may be reported. An open breaker refuses every
#: call for minutes; one line a minute is a signal, one every pass is noise.
RATE_LIMIT_LOG_EVERY_S = 60.0

#: Trade states. ``open`` and ``partial`` are the ones a manager acts on.
STATE_VALIDATED = "validated"
STATE_NOT_COPIED = "not_copied"
STATE_BLOCKED = "blocked"
STATE_SUBMITTED = "submitted"
STATE_ACCEPTED = "accepted"
STATE_REJECTED = "rejected"
STATE_OPEN = "open"
STATE_PARTIAL = "partial"
STATE_CLOSED = "closed"
STATE_REVIEW = "review"

#: States that still need managing or reconciling.
ACTIVE_STATES = (STATE_VALIDATED, STATE_SUBMITTED, STATE_ACCEPTED, STATE_OPEN, STATE_PARTIAL)

#: States that occupy the open-position allowance.
#:
#: A trade sent to review with its position still open is still a position at
#: the broker, so it has to count. Excluding it let a limit of one be exceeded
#: while a trade was waiting on a human: two live positions, two orders placed.
#: Review is included even though some review trades hold no position at all
#: (a fill beyond the final target is sent there before any position exists).
#: The conservative reading is the right one - a trade in review is one a human
#: has to look at before anything else should start.
POSITION_STATES = ACTIVE_STATES + (STATE_REVIEW,)

#: A quote the pipeline already bought is reused for the pre-trade check while
#: it is still younger than this. The pipeline refuses quotes older than its
#: own (shorter) budget, so this is a ceiling on the hand-off, not a relaxation
#: of freshness.
PIPELINE_QUOTE_MAX_AGE_S = 3.0


class _Unreadable:
    """The broker could not be read.

    Distinct from ``None``, which means the broker answered and there is no
    such record. Conflating the two has closed a live position (an unreadable
    position list read as "no position"), and an unreadable order list read as
    "no order" would let a retry place a second order for a trade the broker
    already has - doubling the position. A failed read is not evidence of
    anything.
    """

    def __init__(self, label: str) -> None:
        self._label = label

    def __repr__(self) -> str:
        return self._label


POSITIONS_UNREADABLE = _Unreadable("POSITIONS_UNREADABLE")
ORDERS_UNREADABLE = _Unreadable("ORDERS_UNREADABLE")

#: The correlation tag length the broker accepts. The documented limit is 31
#: characters; the SDK rejects anything longer.
MAX_STRATEGY_ID_LEN = 31


class ExecutionError(RuntimeError):
    """The engine could not carry out a step. The reason is recorded."""


class ExecutionLedger(Protocol):
    """Storage for trades and their state transitions."""

    def open_trade(self, trade: dict) -> str:
        ...

    def update_trade(self, trade: dict) -> bool:
        ...

    def get_trade(self, trade_id: str) -> dict | None:
        ...

    def list_trades(self, *, states: tuple[str, ...] | None = None) -> list[dict]:
        ...

    def record_transition(self, transition: dict) -> None:
        ...

    def transitions(self, trade_id: str) -> list[dict]:
        ...


def trade_id_for(event_key: str) -> str:
    """The correlation tag for a trade.

    It is derived from the event key, so it is the same on every run and on
    every host: a restart recomputes it without needing the database, and the
    broker's own order history can be searched for it.
    """
    digest = (event_key or "").strip().lower()
    if len(digest) < 24:
        digest = f"{digest:0<24}"
    tag = f"RADE-{digest[:24]}"
    return tag[:MAX_STRATEGY_ID_LEN]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class ManagedTrade:
    """One trade, in memory, shaped like the ledger's row."""

    trade_id: str
    event_key: str
    channel: str
    message_id: int
    revision: int
    symbol: str
    side: str
    size: float
    entry: float
    stop: float
    targets: list[float]
    plan: ExitPlan
    state: str = STATE_VALIDATED
    legs_done: int = 0
    current_stop: float | None = None
    broker_order_id: int | None = None
    broker_position_id: int | None = None
    fill_price: float | None = None
    management_stopped: bool = False
    note: str = ""
    #: The best price this trade has seen since the fill, in the direction of
    #: the trade. This is what the trailing stop is measured from. It is
    #: persisted with the plan so a restart does not forget the high-water mark
    #: and quietly loosen the stop.
    best_price: float | None = None
    #: The hash of the message text this trade came from. Two message ids can
    #: carry identical text, and the hash is what makes that visible.
    text_sha256: str = ""
    created_at: str = field(default_factory=_now_iso)
    updated_at: str = field(default_factory=_now_iso)

    def to_row(self) -> dict:
        return {
            "trade_id": self.trade_id,
            "event_key": self.event_key,
            "channel": self.channel,
            "message_id": int(self.message_id),
            "revision": int(self.revision),
            "symbol": self.symbol,
            "side": self.side,
            "size": float(self.size),
            "entry": float(self.entry),
            "stop": float(self.stop),
            "current_stop": self.current_stop,
            "targets": list(self.targets),
            "plan": {
                "policy": self.plan.policy,
                "final_target": self.plan.final_target,
                "ignored_targets": list(self.plan.ignored_targets),
                "lot_step": self.plan.lot_step,
                "min_lot": self.plan.min_lot,
                # Not part of the plan's shape, but this is the only JSON blob
                # the trade carries, and the trailing stop needs the
                # high-water mark to survive a restart.
                "best_price": self.best_price,
                "legs": [
                    {
                        "label": leg.label,
                        "target": leg.target,
                        "fraction": leg.fraction,
                        "quantity": leg.quantity,
                        "managed": leg.managed,
                        "action": leg.action,
                        "stop_after_kind": leg.stop_after_kind,
                        "stop_after_value": leg.stop_after_value,
                        "expected_remaining_after": leg.expected_remaining_after,
                    }
                    for leg in self.plan.legs
                ],
            },
            "state": self.state,
            "legs_done": int(self.legs_done),
            "broker_order_id": self.broker_order_id,
            "broker_position_id": self.broker_position_id,
            "fill_price": self.fill_price,
            "management_stopped": bool(self.management_stopped),
            "note": self.note,
            "text_sha256": self.text_sha256,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_row(cls, row: dict) -> "ManagedTrade | None":
        try:
            plan_blob = row.get("plan") or row.get("plan_json") or {}
            if isinstance(plan_blob, str):
                plan_blob = json.loads(plan_blob)
            legs = []
            for leg in plan_blob.get("legs", []):
                legs.append(ExitLeg(
                    label=leg["label"],
                    target=float(leg["target"]),
                    fraction=float(leg["fraction"]),
                    quantity=float(leg["quantity"]),
                    managed=bool(leg["managed"]),
                    # A plan written before actions existed has no action, and
                    # every leg it could contain closed a quantity.
                    action=leg.get("action", "close"),
                    stop_after_kind=leg.get("stop_after_kind", "none"),
                    stop_after_value=leg.get("stop_after_value"),
                    expected_remaining_after=float(leg.get("expected_remaining_after", 0.0)),
                ))
            plan = ExitPlan(
                policy=str(plan_blob.get("policy", "")),
                side=str(row["side"]),
                entry=float(row["entry"]),
                initial_stop=float(row["stop"]),
                final_target=float(plan_blob.get("final_target", 0.0)),
                total_size=float(row["size"]),
                # Read from the plan, where it was written. Reading it from the
                # trade row silently fell back to 0.01 on every restart, so a
                # broker with a different step came back with the wrong one.
                lot_step=float(plan_blob.get("lot_step", 0.01)),
                min_lot=float(plan_blob.get("min_lot", 0.01)),
                legs=tuple(legs),
                ignored_targets=tuple(float(t) for t in plan_blob.get("ignored_targets", [])),
            )
            targets = row.get("targets") or []
            if isinstance(targets, str):
                targets = json.loads(targets)
            return cls(
                trade_id=str(row["trade_id"]),
                event_key=str(row["event_key"]),
                channel=str(row.get("channel", "")),
                message_id=int(row.get("message_id", 0) or 0),
                revision=int(row.get("revision", 0) or 0),
                symbol=str(row.get("symbol", "")),
                side=str(row["side"]),
                size=float(row["size"]),
                entry=float(row["entry"]),
                stop=float(row["stop"]),
                targets=[float(t) for t in targets],
                plan=plan,
                state=str(row.get("state", STATE_VALIDATED)),
                legs_done=int(row.get("legs_done", 0) or 0),
                current_stop=(float(row["current_stop"])
                              if row.get("current_stop") is not None else None),
                broker_order_id=(int(row["broker_order_id"])
                                 if row.get("broker_order_id") is not None else None),
                broker_position_id=(int(row["broker_position_id"])
                                    if row.get("broker_position_id") is not None else None),
                fill_price=(float(row["fill_price"])
                            if row.get("fill_price") is not None else None),
                management_stopped=bool(row.get("management_stopped")),
                note=str(row.get("note", "") or ""),
                best_price=(float(plan_blob["best_price"])
                            if plan_blob.get("best_price") is not None else None),
                text_sha256=str(row.get("text_sha256", "") or ""),
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            return None


def _require_size(name: str, value: Any) -> float:
    """A size rule number, or a refusal to build the engine without one.

    ``None`` is not a mode here. It used to mean "size from equity", which is
    the behaviour the confirmed rule forbids, so it is rejected at construction
    rather than discovered on the first signal.
    """
    if value is None:
        raise ValueError(
            f"{name} is required: the engine places orders at a fixed size and "
            "inside a dollar ceiling, and has no other sizing mode")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name}={value!r} is not a number") from None
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"{name}={number!r} must be a finite positive number")
    return number


class ExecutionEngine:
    """Submits, manages and reconciles demo trades."""

    def __init__(self, *, broker: Broker, ledger: ExecutionLedger,
                 notifier: Any = None,
                 log: Callable[[str], None] = print,
                 manage_every_s: float = 5.0,
                 fill_timeout_s: float = 300.0,
                 max_stop_attempts: int = 10,
                 stop_wait_s: float = 600.0,
                 min_entry_r: float = 0.4,
                 limits: RiskLimits | None = None,
                 duplicate_window_s: float = 900.0,
                 exit_policy: str = POLICY_TRAIL_PROFIT,
                 trail_engage_r: float = 0.3,
                 trail_distance_r: float = 0.3,
                 fixed_lots: float,
                 max_trade_risk_usd: float,
                 max_target_waits: int = 6,
                 copy_exits: bool = True,
                 announcement_tolerance_pips: float = 2.0):
        self.broker = broker
        self.ledger = ledger
        self.notifier = notifier
        self.log = log
        self.manage_every_s = float(manage_every_s)
        #: How long an accepted order may go without a position before the
        #: trade is sent to review instead of being managed as if it filled.
        self.fill_timeout_s = float(fill_timeout_s)
        #: How many times a stop move may be refused before a human is asked.
        #: A refusal caused by the price moving is transient and is retried;
        #: one that persists is not.
        self.max_stop_attempts = int(max_stop_attempts)
        #: How long a breakeven move may wait for room before it is armed one
        #: spread behind the fill instead. Waiting is safe but it is not
        #: protection: with no deadline a wide spread leaves the trade riding
        #: to the final target on its original stop, which is a full 1R.
        self.stop_wait_s = float(stop_wait_s)
        #: The smallest reward:risk an entry may have, measured from the price
        #: we would actually pay to the final target, against the distance from
        #: that price to the stop. Below this the trade is priced to lose.
        #:
        #: 0.4 is arithmetic, and it belongs to ``trail_to_target``. Under that
        #: policy a call has four outcomes: never reach TP1 (-1R), reach TP1 and
        #: stop at breakeven (0R), reach TP2 and stop there (r2), reach the final
        #: target (r3). With the channel's own measured TP1 reach rate of 79.4 %
        #: over twelve months, and the conditional shape from the resolved shadow
        #: calls (P(final|TP1) = 17/33, P(TP2 only|TP1) = 7/33, median
        #: r2/r3 = 1.40/2.25), expected value is 0.513 * r3 - 0.206, which is
        #: zero at r3 = 0.40.
        #:
        #: The floor used to be 0.9, which was the break-even of ``hold_to_final``
        #: (0.322 / 0.363 = 0.89). That policy paid nothing at all for a call
        #: that reached TP1 and pulled back, so it needed almost a full 1R still
        #: on the table to be worth taking. ``trail_to_target`` parks the stop on
        #: the target the call has passed, so the same call now pays the target
        #: instead of zero and the entry no longer has to carry the whole
        #: reward. Keeping 0.9 under the new policy is not conservative, it is
        #: mis-calibrated: on 2026-12-09 it refused every single signal, because
        #: the market had already run past TP1 before the order could be placed.
        #:
        #: At the recent six-month TP1 rate of 88.5 % the break-even is 0.20R;
        #: 0.4 is the pessimistic end of the same calculation.
        #:
        #: It is deliberately measured to the FINAL target. The first target is
        #: not an exit under this policy, so measuring to it would refuse trades
        #: that still have two targets ahead of them.
        #:
        #: 0 disables the gate, and that is a decision someone has to make on
        #: purpose rather than a default.
        self.min_entry_r = max(0.0, float(min_entry_r))
        #: The pre-trade limits. They gate new orders only; an open trade is
        #: always still managed, because abandoning open risk is worse than
        #: the loss the breaker is trying to cap.
        self.limits = limits or RiskLimits()
        #: The verdict of the most recent guard evaluation, for the status page.
        self._last_guard: GuardVerdict | None = None
        #: When a rate limit was last reported, so an open breaker produces one
        #: line a minute instead of one every management pass.
        self._rate_limit_logged_at = 0.0
        #: Recent spreads, for the stop buffer's floor. A single quote can be
        #: crossed, stale or locked, and the buffer is what decides whether a
        #: breakeven stop is safe to arm.
        self._spreads: deque[float] = deque(maxlen=SPREAD_SAMPLES)
        #: How far back to look for the same signal text posted again. The
        #: channel re-posts calls as separate messages, so the id-based
        #: uniqueness constraint cannot catch it. 0 disables the check.
        self.duplicate_window_s = float(duplicate_window_s)
        #: Which exit policy a new trade is built against. The confirmed one
        #: holds the position through the intermediate targets; the earlier
        #: one takes profit in thirds and is only used when named.
        self.exit_policy = str(exit_policy)
        #: How far in profit a trade must be, in R, before the stop starts
        #: ratcheting. Below it the stop it was given applies, so the trade can
        #: still lose what it was always going to lose. 0.3 is where the
        #: measurement puts the knee: tightening earlier clips trades that
        #: merely wobble, later and the giveback is already large.
        self.trail_engage_r = max(0.0, float(trail_engage_r))
        #: How far behind the best price the stop sits, in R. 0.3 means a trade
        #: that reaches +0.73R keeps +0.43R when it turns round. The two
        #: numbers are measured, not preferred: see
        #: ``scripts/measure_trailing_stops.py`` and the table in
        #: ``ladder._trail_profit_plan``.
        self.trail_distance_r = max(0.0, float(trail_distance_r))
        #: The size rule. Both numbers are required, and neither has a default.
        #:
        #: They used to be optional, with ``None`` meaning "fall back to
        #: risk-fraction sizing". That fallback was the confirmed rule's
        #: opposite: an engine started without ``MIRROR_FIXED_LOTS`` would size
        #: each order from equity instead of refusing, which is exactly the
        #: behaviour "exactly 0.03 lots or refuse" rules out. An engine that
        #: cannot state its size and its ceiling now cannot be constructed.
        #:
        #: The pipeline still offers risk-fraction sizing for the paper mirror.
        #: That is observation; this is the component that sends orders.
        self.fixed_lots = _require_size("fixed_lots", fixed_lots)
        self.max_trade_risk_usd = _require_size("max_trade_risk_usd",
                                                max_trade_risk_usd)
        #: How many management passes the broker's attached take profit is given
        #: to close the final leg before the manager closes the position itself.
        #: The broker normally fills it within a second or two; this is the
        #: bound on waiting, not a target.
        self.max_target_waits = max(1, int(max_target_waits))
        #: Whether to act on the trader's target-hit announcements. The price
        #: ladder remains the fallback when no announcement arrives.
        self.copy_exits = bool(copy_exits)
        #: The announced pip value is an exact fingerprint in the archive, but
        #: the channel rounds. Two pips (0.2 of a point) absorbs rounding without
        #: matching a different trade's target.
        self.announcement_tolerance_pips = max(0.0, float(announcement_tolerance_pips))
        #: The startup read of what the guards depend on, once it has been made.
        self._preflight: dict | None = None
        #: Serialises order submission. The listener thread and the management
        #: thread can both reach a trade that has not been submitted yet, and
        #: two concurrent submissions would each pass the "does the broker
        #: already have this order" check before either had placed one.
        self._submit_lock = threading.Lock()
        #: The listener thread can act on a target-hit announcement while the
        #: management thread is closing the same leg from the price ladder.
        #: Both paths take this lock so one position cannot be closed twice.
        self._management_lock = threading.RLock()
        #: Orders this process has actually submitted. A restart starts empty,
        #: which is when the broker's history is read once to rebuild it. After
        #: that the duplicate-order check does not pay for a history call on
        #: every signal.
        self._known_orders: dict[str, Any] = {}

    def guard_state(self) -> dict:
        """What the pre-trade guards are enforcing, and the last verdict.

        ``limits.describe()`` lists the checks that are switched off as well as
        the ones in force, so a disabled control cannot read as a passing one.
        """
        return {
            "limits": self.limits.describe(),
            # Reported beside the guards because it is one, even though it is
            # a price rule rather than an account limit. Without it the
            # deployed floor can only be inferred from the environment, and an
            # env var that never reached this service is exactly how the 15 s
            # poll survived its own fix.
            "entry_floor_r": self.min_entry_r,
            "last_verdict": (self._last_guard.to_dict()
                             if self._last_guard is not None else None),
            "preflight": self._preflight,
        }

    def pause(self, *, reason: str, changed_by: str) -> dict:
        """Throw the switch. Writes the shared row, not a local flag."""
        return self.ledger.set_paused(paused=True, reason=reason,
                                      changed_by=changed_by)

    def resume(self, *, reason: str, changed_by: str) -> dict:
        return self.ledger.set_paused(paused=False, reason=reason,
                                      changed_by=changed_by)

    def pause_state(self) -> dict:
        try:
            control = self.ledger.control()
        except Exception as exc:
            return {"paused": None, "reason": f"unreadable: {type(exc).__name__}",
                    "changed_at": None, "changed_by": ""}
        if control is None:
            return {"paused": False, "reason": "the pause switch has never been set",
                    "changed_at": None, "changed_by": ""}
        return control

    def guard_preflight(self) -> dict:
        """Read what the guards need once, at startup, and report it.

        A missing risk table or an unreadable equity fails closed at the first
        signal, which is the right behaviour but is silent until a signal
        arrives - and on a deployment that can be days. Reading the same three
        things at boot turns a misconfigured deploy into a line in the log and a
        field on /api/status instead of a copier that quietly never copies.

        This reads; it never writes. Nothing here changes the state it checks.
        """
        report: dict = {"readable": True, "problems": []}
        for name in ("risk_state", "control"):
            try:
                report[name] = getattr(self.ledger, name)()
            except Exception as exc:
                report["readable"] = False
                report["problems"].append(f"{name}: {type(exc).__name__}: {exc}")
        try:
            report["equity"] = float(self.broker.equity())
        except Exception as exc:
            report["readable"] = False
            report["problems"].append(f"equity: {type(exc).__name__}: {exc}")
        report["limits"] = self.limits.describe()
        report["room"] = self._risk_room(report.get("equity"))
        self._preflight = report
        return report

    def _risk_room(self, equity: Any) -> dict:
        """How much room the account has left, computed read-only.

        The risk state is written only when a signal is evaluated, so on a quiet
        deployment it is empty and the dashboard would show nothing about the
        drawdown or the daily breaker at all. This reports what the guards *would*
        say if a signal arrived now, without seeding or persisting anything.

        With no stored state the current equity stands in for both the day's
        opening equity and the peak, which is exactly what the first signal of
        the day would record.
        """
        try:
            value = float(equity or 0.0)
        except (TypeError, ValueError):
            value = 0.0
        try:
            stored = RiskState.from_dict(self.ledger.risk_state())
        except Exception:
            stored = None
        day_start = (stored.day_start_equity if stored and stored.day_start_equity > 0
                     else value)
        peak = stored.peak_equity if stored and stored.peak_equity > 0 else value
        limits = self.limits
        out: dict[str, Any] = {
            "equity": value or None,
            "day_start_equity": day_start or None,
            "peak_equity": peak or None,
            "stored": stored is not None,
        }
        if peak > 0 and limits.max_drawdown_fraction > 0:
            floor = peak * (1.0 - limits.max_drawdown_fraction)
            out["drawdown_floor"] = round(floor, 2)
            out["drawdown_room"] = round(value - floor, 2)
        floor_rule = daily_loss_floor(limits, day_start)
        if floor_rule is not None:
            floor, _how = floor_rule
            out["daily_floor"] = round(floor, 2)
            out["daily_room"] = round(value - floor, 2)
        return out

    # -- helpers ----------------------------------------------------------

    def _fill_window_expired(self, trade: ManagedTrade) -> bool:
        try:
            created = datetime.fromisoformat(str(trade.created_at))
        except (TypeError, ValueError):
            return False
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - created).total_seconds()
        return age > self.fill_timeout_s

    @staticmethod
    def _quote_from_result(result: PipelineResult | None):
        """The quote the pipeline already paid for, if it is still usable.

        Re-reading the broker here cost a second round-trip on every signal,
        after the listener had already bought one for sizing. The quote is a
        snapshot with its own timestamp, so age is checked rather than assumed.
        """
        intent = (result.order_intent or {}) if result is not None else {}
        quote = intent.get("quote")
        if not isinstance(quote, dict):
            return None
        try:
            bid, ask = float(quote["bid"]), float(quote["ask"])
            stamped = datetime.fromisoformat(str(quote["quoted_at"]))
            stamped = as_utc(stamped)
        except (KeyError, TypeError, ValueError):
            return None
        age = (datetime.now(timezone.utc) - stamped).total_seconds()
        if age < -1.0 or age > PIPELINE_QUOTE_MAX_AGE_S:
            return None
        if not (math.isfinite(bid) and math.isfinite(ask)) or bid <= 0 or ask <= 0:
            return None
        return SimpleNamespace(bid=bid, ask=ask, quoted_at=stamped)

    @staticmethod
    def _equity_from_result(result: PipelineResult | None) -> float | None:
        """The equity the pipeline already read for sizing, if it reported it."""
        intent = (result.order_intent or {}) if result is not None else {}
        if intent.get("equity_is_live") is not True:
            return None
        try:
            value = float(intent["equity_at_sizing"])
        except (KeyError, TypeError, ValueError):
            return None
        return value if math.isfinite(value) and value > 0 else None

    @staticmethod
    def _channel_lag_ms(message: MessageEnvelope) -> float:
        try:
            lag = (as_utc(message.received_at) - as_utc(message.posted_at))
            return max(0.0, lag.total_seconds() * 1000.0)
        except (TypeError, ValueError, AttributeError):
            return 0.0

    def _entry_outcome(self, message: MessageEnvelope, started: float,
                       outcome: dict) -> dict:
        """Attach the two latency numbers that decide whether we are fast enough."""
        outcome = dict(outcome)
        outcome["channel_lag_ms"] = round(self._channel_lag_ms(message), 1)
        outcome["order_latency_ms"] = round((time.monotonic() - started) * 1000.0, 1)
        if outcome.get("executed"):
            self.log(f"entry latency id={message.message_id}: "
                     f"channel lag {outcome['channel_lag_ms']:.0f}ms, "
                     f"order ack {outcome['order_latency_ms']:.0f}ms")
        return outcome

    def _notify(self, trade_id: str, kind: str, text: str) -> None:
        """Send one lifecycle notification, recording the outcome."""
        if self.notifier is None:
            return
        try:
            from rade.observer.notify import notify_event

            notify_event(trade_id, kind, text, self.notifier, ledger=self.ledger)
        except Exception as exc:  # a notification failure must not stop trading
            self.log(f"notification failed for {trade_id}: {type(exc).__name__}")

    def _transition(self, trade: ManagedTrade, stage: str, status: str,
                    detail: str = "", *, payload: dict | None = None) -> None:
        """Record one state transition."""
        self.ledger.record_transition({
            "trade_id": trade.trade_id,
            "event_key": trade.event_key,
            "stage": stage,
            "status": status,
            "detail": detail,
            "broker_order_id": trade.broker_order_id,
            "broker_position_id": trade.broker_position_id,
            "message_id": trade.message_id,
            "revision": trade.revision,
            "payload": payload or {},
            "created_at": _now_iso(),
        })

    def _save(self, trade: ManagedTrade) -> None:
        trade.updated_at = _now_iso()
        self.ledger.update_trade(trade.to_row())

    def _blocked(self, trade: ManagedTrade, stage: str, reason: str) -> ManagedTrade:
        trade.state = STATE_BLOCKED
        trade.note = reason
        self._transition(trade, stage, STATE_BLOCKED, reason)
        self._save(trade)
        self._notify(trade.trade_id, "blocked", f"[BLOCKED] {reason}")
        return trade

    # -- entry ------------------------------------------------------------

    def execute(self, result: PipelineResult, message: MessageEnvelope) -> dict:
        """Act on a signal, measuring the time from receipt to the broker ack."""
        started = time.monotonic()
        return self._entry_outcome(message, started, self._execute(result, message))

    def _execute(self, result: PipelineResult, message: MessageEnvelope) -> dict:
        """Act on a validated signal.

        Only a market call is ever sent. A LIMIT call is recorded as *not
        copied*, because the current policy excludes LIMIT orders.
        """
        trade_id = trade_id_for(result.event_key)

        if result.status == STATUS_EXIT_ANNOUNCEMENT:
            return self.apply_exit_announcement(result, message)
        if result.status != STATUS_PAPER_INTENT:
            # Blocked, skipped, or sent to a human. Nothing is sent to the
            # broker and nothing is recorded as a trade.
            return {"executed": False, "reason": f"signal status {result.status}"}

        intent = result.order_intent or {}
        signal = result.signal or {}
        entry_type = str(signal.get("entry_type") or intent.get("type") or "")
        if entry_type != "market":
            return self._not_copied(result, message, trade_id,
                                    "LIMIT orders excluded by current policy")

        # The channel re-posts the same call as a second message with its own
        # id, and the database's uniqueness constraint is keyed on the id, so
        # it cannot see that the two are one idea. Copying both would double
        # the risk on a single view of the market.
        repeated = self._same_signal_recently(message, trade_id)
        if repeated is not None:
            reason = (f"an identical signal was already copied as trade "
                      f"{repeated.get('trade_id')} (message "
                      f"{repeated.get('message_id')}); this is the same call "
                      "posted again, so it is not copied twice")
            return self._not_copied(result, message, trade_id, reason)

        spec = self.broker.spec()
        if not spec.verified:
            return self._blocked_new(result, message, trade_id, spec.unconfirmed_reason or
                                      "the broker specification is not verified")

        side = str(signal.get("side") or "")
        size = float(intent.get("size_lots") or 0.0)
        entry = float(signal.get("published_entry") or 0.0)
        stop = float(signal.get("stop_loss") or 0.0)
        targets = [float(t) for t in (signal.get("take_profits") or [])]

        try:
            plan = build_exit_plan(side=side, entry=entry, stop=stop, targets=targets,
                                    size=size, lot_step=spec.lot_step, min_lot=spec.min_lot,
                                    policy=self.exit_policy)
        except LadderError as exc:
            return self._blocked_new(result, message, trade_id, str(exc))

        trade = ManagedTrade(
            trade_id=trade_id,
            event_key=result.event_key,
            channel=message.channel,
            message_id=int(message.message_id),
            revision=int(message.revision),
            symbol=spec.symbol,
            side=side,
            size=size,
            entry=entry,
            stop=stop,
            targets=targets,
            plan=plan,
            current_stop=stop,
            state=STATE_VALIDATED,
            text_sha256=text_hash(message.text),
        )
        outcome = self.ledger.open_trade(trade.to_row())
        if outcome != "inserted":
            # The trade is already known. Reconcile instead of resubmitting.
            existing = self.ledger.get_trade(trade_id)
            self.log(f"trade {trade_id} already exists; reconciling instead of resubmitting")
            if existing:
                trade = ManagedTrade.from_row(existing) or trade
            return self.reconcile_trade(trade)

        self._transition(trade, "validated", "validated",
                         f"ladder: {plan.description()}",
                         payload={"plan": trade.to_row()["plan"]})
        self._save(trade)

        # The per-trade cap says how much this signal may lose. It says nothing
        # about the day, the account, or whether the market has moved since the
        # channel posted. Those are asked here, immediately before the order,
        # against an equity read at this moment rather than at startup.
        blocked = self._pre_trade_check(trade, spec, result=result)
        if blocked is not None:
            return blocked

        self._notify(trade.trade_id, "signal",
                     f"[SIGNAL] {side.upper()} {spec.symbol} market {size:g} lot; "
                     f"SL {stop:g}, final TP {plan.final_target:g}. "
                     f"Plan: {plan.description()}")

        return self.submit(trade)

    def _same_signal_recently(self, message: MessageEnvelope,
                              trade_id: str) -> dict | None:
        """A trade already opened from identical text, inside the window.

        Fails closed in the direction that matters: if the lookup itself
        fails, the signal is treated as a repeat and not copied, because the
        alternative is placing an order the guard could not check.
        """
        if self.duplicate_window_s <= 0:
            return None
        since = (datetime.now(timezone.utc)
                 - timedelta(seconds=self.duplicate_window_s)).isoformat()
        try:
            found = self.ledger.same_text_recently(
                text_hash(message.text), since=since, exclude_trade_id=trade_id)
        except Exception as exc:
            self.log(f"could not check for a repeated signal: "
                     f"{type(exc).__name__}: {exc}")
            return {"trade_id": "unknown", "message_id": "unknown",
                    "lookup_failed": True}
        return found

    def _verify_order_size(self, trade: ManagedTrade, spec: BrokerSpec,
                           reference: float) -> str:
        """Recheck the exact lot and its dollar risk, broker-side. Empty is ok.

        This is deliberately a second opinion. The pipeline already sized this
        order, but the pipeline is not what sends it, and the two can disagree:
        a trade resumed from the ledger carries whatever ``size_lots`` was
        written, and a signal that reached the engine by any path other than the
        pipeline was never sized by it at all. The checks below are the same
        functions the pipeline uses, so there is one implementation of the
        arithmetic and two places that apply it.

        ``reference`` is the price the stop is measured from: the ask for a buy
        and the bid for a sell, read immediately before submission, matching
        what the pipeline used when it sized the intent.

        Returns a reason when the order must not be sent, otherwise ``""``.
        """
        broker_spec = LotSpec(
            contract_units_per_lot=spec.contract_units_per_lot,
            lot_step=spec.lot_step,
            min_lot=spec.min_lot,
            max_lot=spec.max_lot,
            verified=bool(spec.verified),
        )

        usable, reason = check_broker_lot(lots=trade.size, spec=broker_spec)
        if usable is None:
            return f"the order size was refused at submission: {reason}"

        stop_distance = abs(float(reference) - float(trade.stop))

        if usable > self.fixed_lots + 1e-9:
            # The configured lot is a ceiling on size, not the size. A size
            # below it is the pipeline fitting the order to the risk budget; a
            # size above it is a bug, and no tight stop may raise the ceiling.
            return (f"the order size {usable:g} is larger than the configured "
                    f"maximum {self.fixed_lots:g}; a tight stop does not raise "
                    "the size ceiling")
        sized, reason = check_fixed_lot(
            lots=usable, spec=broker_spec, stop_distance=stop_distance,
            max_risk_usd=self.max_trade_risk_usd)
        if sized is None:
            return f"the order was refused at submission: {reason}"
        return ""

    def _pre_trade_check(self, trade: ManagedTrade,
                         spec: BrokerSpec | None = None, *,
                         result: PipelineResult | None = None) -> dict | None:
        """Run the account-level guards. Returns an outcome when blocked.

        Every read here fails closed. An equity that cannot be read, a risk
        state that cannot be read, or a pause switch that cannot be fetched all
        mean "do not place this order". The risk-state *write* is deliberately
        not here: the breaker must not add a round-trip before an order whose
        whole purpose is to leave in under two seconds. It is committed once
        the broker has accepted the order.
        """
        quote = self._quote_from_result(result)
        if quote is None:
            try:
                quote = self.broker.quote()
            except Exception as exc:
                return self._guard_blocked(
                    trade, f"the quote could not be read: {type(exc).__name__}: {exc}")

        # The price itself is checked before any guard that compares against
        # it. A crossed or non-positive book produces numbers that pass every
        # inequality below - a negative spread is under any positive limit -
        # so the quote has to be refused as data, not measured as a market.
        unusable = quote_problem(quote)
        if unusable is not None:
            return self._guard_blocked(trade, unusable)

        equity = self._equity_from_result(result)
        if equity is None:
            try:
                equity = float(self.broker.equity())
            except Exception as exc:
                return self._guard_blocked(
                    trade, "the account equity could not be read, so no size can be "
                           f"computed safely: {type(exc).__name__}: {exc}")

        # The pause switch and the breaker's stored state are independent
        # reads. Doing them one after the other put two store round-trips in
        # series on the hot path; there is no dependency between them.
        risk_row: Any = None
        control: dict | None = None
        with ThreadPoolExecutor(max_workers=2) as pool:
            risk_future = pool.submit(self.ledger.risk_state)
            control_future = pool.submit(self.ledger.control)
            try:
                risk_row = risk_future.result()
            except Exception as exc:
                return self._guard_blocked(
                    trade, "the daily-loss state could not be read, so the "
                           f"breaker cannot be evaluated: {type(exc).__name__}: {exc}")
            try:
                control = control_future.result()
            except Exception as exc:
                return self._guard_blocked(
                    trade, "the pause switch could not be read, so execution is "
                           f"treated as paused: {type(exc).__name__}: {exc}")

        try:
            stored = RiskState.from_dict(risk_row)
            state = stored or RiskState(day=utc_day(), day_start_equity=equity,
                                        peak_equity=equity)
            state = state.rolled(equity)
        except Exception as exc:
            return self._guard_blocked(
                trade, "the daily-loss state could not be rolled forward, so the "
                       f"breaker cannot be evaluated: {type(exc).__name__}: {exc}")
        # Carry the rolled state to submit(); persisting it here would put a
        # write on the critical path before the order.
        setattr(trade, "_pending_risk_state", state.to_dict())

        paused: bool | None
        pause_reason = ""
        if control is None:
            # No row yet is a known absence, not an unknown: the switch has
            # never been thrown. It is still reported, not assumed silently.
            paused, pause_reason = False, "the pause switch has never been set"
        else:
            paused = bool(control.get("paused"))
            pause_reason = str(control.get("reason") or "")

        spread = float(quote.ask) - float(quote.bid)
        reference = float(quote.ask) if trade.side == "buy" else float(quote.bid)
        # Only movement *against* us counts as slippage - see adverse_drift for
        # why the absolute distance was the wrong measure here.
        slippage = adverse_drift(trade.side, float(trade.entry or 0.0), reference)

        # The pipeline checked the stop against the quote it held at intake.
        # This is a second quote, read later, and in that gap the market can
        # cross the published stop. Placing anyway would send an order whose
        # stop is already triggered - a fill followed immediately by a stop-out,
        # paying the spread for nothing. The stop side is a property of the
        # market, not of the signal, so it is re-checked here.
        if ((trade.side == "buy" and float(trade.stop) >= reference)
                or (trade.side == "sell" and float(trade.stop) <= reference)):
            side_word = "below" if trade.side == "buy" else "above"
            return self._guard_blocked(
                trade,
                f"the market has crossed the published stop: a {trade.side} "
                f"stop at {trade.stop:g} is not {side_word} the current "
                f"reference price {reference:g}")

        # D1: what is left to earn, from the price we would actually pay.
        #
        # The pipeline checks the *published* plan. The published plan is not
        # what we buy. Two of the nine fills in the ledger were priced at 0.56R
        # and 0.40R after the fill while their published entries were 1.80R and
        # 1.50R - the call was fine and our entry is what destroyed it. So this
        # measures the trade we are about to open, not the one the channel
        # described, and it needs no assumption about latency: the quote, the
        # stop and the final target are enough.
        #
        # A market already at or past the final target is left alone here. That
        # case is decided by the fill, not by the quote, and
        # ``_fill_beyond_final_target`` already has a story for it; two rules
        # firing on one trade would produce two stories.
        measured = self._entry_reward_risk(trade, reference)
        if measured is not None:
            r_at_entry, remaining, risk_from_entry = measured
            if (remaining > 0 and self.min_entry_r > 0
                    and r_at_entry < self.min_entry_r):
                return self._entry_r_blocked(
                    trade, reference=reference, remaining=remaining,
                    risk_from_entry=risk_from_entry, r_at_entry=r_at_entry)

        # The size is verified here, against this quote and this broker spec,
        # rather than trusted from the intent that arrived from the pipeline.
        if spec is None:
            try:
                spec = self.broker.spec()
            except Exception as exc:
                return self._guard_blocked(
                    trade, "the broker specification could not be read, so the "
                           f"order size cannot be verified: {type(exc).__name__}: {exc}")
        size_problem = self._verify_order_size(trade, spec, reference)
        if size_problem:
            return self._guard_blocked(trade, size_problem)

        try:
            others = [row for row in self.ledger.list_trades(states=POSITION_STATES)
                      if row.get("trade_id") != trade.trade_id]
        except Exception as exc:
            return self._guard_blocked(
                trade, "the open-position count could not be read: "
                       f"{type(exc).__name__}: {exc}")

        snapshot = RiskSnapshot(
            equity=equity,
            day_start_equity=state.day_start_equity,
            peak_equity=state.peak_equity,
            open_positions=len(others),
            spread=spread,
            slippage=slippage,
            # The stop distance the channel published. Without it the drift is
            # a bare number: 9 points is fine on a 20-point stop and fatal on a
            # 4-point one, which is exactly the difference between the 1.16 and
            # the 2.32 in the ledger.
            stop_distance=abs(float(trade.entry or 0.0) - float(trade.stop)),
            paused=paused,
            pause_reason=pause_reason,
        )
        verdict: GuardVerdict = evaluate_guards(self.limits, snapshot)
        self._last_guard = verdict
        if verdict.allowed:
            self._transition(trade, "risk", "guard_passed", verdict.reason,
                             payload={"snapshot": snapshot.__dict__,
                                      "checks": verdict.checks})
            self._save(trade)
            return None
        return self._guard_blocked(trade, verdict.reason, verdict=verdict,
                                   snapshot=snapshot)

    def _guard_blocked(self, trade: ManagedTrade, reason: str, *,
                       verdict: GuardVerdict | None = None,
                       snapshot: RiskSnapshot | None = None) -> dict:
        """Record a refusal by the account-level guards. Nothing is sent."""
        trade.state = STATE_BLOCKED
        trade.note = reason
        self._transition(trade, "risk", "guard_blocked", reason,
                         payload={"snapshot": getattr(snapshot, "__dict__", None),
                                  "checks": getattr(verdict, "checks", None)})
        self._save(trade)
        self._notify(trade.trade_id, "blocked", f"[BLOCKED] {reason}")
        return {"executed": False, "trade_id": trade.trade_id, "reason": reason,
                "state": STATE_BLOCKED, "guard": True}

    def _entry_reward_risk(self, trade: ManagedTrade, reference: float
                           ) -> tuple[float, float, float] | None:
        """Reward:risk from a price we would pay, to the final target.

        Returns ``(r, remaining, risk)``, or ``None`` when the question cannot
        be asked - a plan with no final target, or a reference that sits on the
        stop (which the caller has already refused).

        ``remaining`` keeps its sign on purpose. For a sell it is
        ``reference - final``, so a market already past the final target
        returns a negative number. Taking an absolute value here would turn the
        worst possible entry into the best-looking one.
        """
        final = float(trade.plan.final_target or 0.0)
        if final <= 0 or not math.isfinite(final):
            return None
        try:
            price = float(reference)
        except (TypeError, ValueError):
            return None
        remaining = (final - price) if trade.side == "buy" else (price - final)
        risk = abs(price - float(trade.stop))
        if risk <= 0 or not math.isfinite(risk):
            return None
        return remaining / risk, remaining, risk

    def _entry_r_blocked(self, trade: ManagedTrade, *, reference: float,
                         remaining: float, risk_from_entry: float,
                         r_at_entry: float) -> dict:
        """Refuse an entry whose reward from this price is too thin.

        The numbers go into the transition payload as well as the sentence, so
        a refusal can be audited months later without re-deriving the quote.
        """
        final = float(trade.plan.final_target)
        reason = (
            f"the remaining reward is too small for the risk: from {reference:g} "
            f"to the final target {final:g} pays {remaining:.2f}, while the stop "
            f"at {trade.stop:g} risks {risk_from_entry:.2f} - a reward:risk of "
            f"{r_at_entry:.2f}, below the {self.min_entry_r:.2f} floor. Below "
            "that floor the trade loses money at the channel's measured hit "
            "rate, however good the call was at its published entry")
        trade.state = STATE_BLOCKED
        trade.note = reason
        self._transition(trade, "entry", "below_min_r", reason,
                         payload={"reference": reference,
                                  "published_entry": trade.entry,
                                  "stop": trade.stop,
                                  "final_target": final,
                                  "remaining_reward": remaining,
                                  "risk_from_entry": risk_from_entry,
                                  "r_at_entry": r_at_entry,
                                  "min_entry_r": self.min_entry_r})
        self._save(trade)
        self._notify(trade.trade_id, "blocked", f"[BLOCKED] {reason}")
        self.log(f"entry refused at {trade.trade_id}: r {r_at_entry:.2f} < "
                 f"{self.min_entry_r:.2f} (from {reference:g} to {final:g}, "
                 f"stop {trade.stop:g}, published entry {trade.entry:g})")
        return {"executed": False, "trade_id": trade.trade_id, "reason": reason,
                "state": STATE_BLOCKED, "r_at_entry": r_at_entry,
                "min_entry_r": self.min_entry_r}

    def _flag_fill_below_gate(self, trade: ManagedTrade) -> None:
        """Record a fill whose reward:risk fell below the entry floor.

        The gate runs before the order, against a quote; the fill can be worse
        than that quote. This does not stop management - the position exists,
        and abandoning it is worse than the thin edge it was opened on - but it
        puts the number in the record, so a thin fill is visible afterwards
        instead of having to be inferred from the prices.
        """
        if self.min_entry_r <= 0 or trade.fill_price is None:
            return
        measured = self._entry_reward_risk(trade, float(trade.fill_price))
        if measured is None:
            return
        r_at_fill, remaining, risk = measured
        if remaining <= 0 or r_at_fill >= self.min_entry_r:
            return
        detail = (
            f"the fill at {trade.fill_price:g} left a reward:risk of "
            f"{r_at_fill:.2f} to the final target {trade.plan.final_target:g} "
            f"(published entry {trade.entry:g}, floor {self.min_entry_r:.2f}). "
            "The position is still managed, but its edge is thinner than the "
            "entry rule allows and the slippage is the reason")
        trade.note = detail
        self._transition(trade, "fill", "below_min_r", detail,
                         payload={"fill_price": trade.fill_price,
                                  "published_entry": trade.entry,
                                  "stop": trade.stop,
                                  "final_target": trade.plan.final_target,
                                  "remaining_reward": remaining,
                                  "risk_from_entry": risk,
                                  "r_at_fill": r_at_fill,
                                  "min_entry_r": self.min_entry_r})
        self._save(trade)
        self.log(f"fill below the entry floor at {trade.trade_id}: "
                 f"r {r_at_fill:.2f} < {self.min_entry_r:.2f}")

    def _commit_risk_state(self, trade: ManagedTrade) -> None:
        """Persist the rolled breaker state after the broker has accepted.

        A failed write is logged, not treated as a failed order: the position
        already exists, and the next signal recomputes the state from equity.
        """
        pending = getattr(trade, "_pending_risk_state", None)
        if not pending:
            return
        try:
            self.ledger.save_risk_state(**pending)
        except Exception as exc:
            self.log(f"risk state could not be saved after order: "
                     f"{type(exc).__name__}: {exc}")
        finally:
            try:
                delattr(trade, "_pending_risk_state")
            except AttributeError:
                pass

    def _not_copied(self, result: PipelineResult, message: MessageEnvelope,
                    trade_id: str, reason: str) -> dict:
        trade = ManagedTrade(
            trade_id=trade_id,
            event_key=result.event_key,
            channel=message.channel,
            message_id=int(message.message_id),
            revision=int(message.revision),
            symbol=str((result.signal or {}).get("instrument", "")),
            side=str((result.signal or {}).get("side", "")),
            size=0.0,
            entry=float((result.signal or {}).get("published_entry") or 0.0),
            stop=float((result.signal or {}).get("stop_loss") or 0.0),
            targets=[float(t) for t in ((result.signal or {}).get("take_profits") or [])],
            plan=ExitPlan(policy="none", side="", entry=0.0, initial_stop=0.0,
                          final_target=0.0, total_size=0.0, lot_step=0.01, min_lot=0.01),
            state=STATE_NOT_COPIED,
            note=reason,
        )
        self.ledger.open_trade(trade.to_row())
        self._transition(trade, "policy", STATE_NOT_COPIED, reason)
        self._save(trade)
        self._notify(trade.trade_id, "not_copied", f"[NOT COPIED] {reason}")
        return {"executed": False, "trade_id": trade_id, "reason": reason,
                "state": STATE_NOT_COPIED}

    def _blocked_new(self, result: PipelineResult, message: MessageEnvelope,
                     trade_id: str, reason: str) -> dict:
        trade = ManagedTrade(
            trade_id=trade_id,
            event_key=result.event_key,
            channel=message.channel,
            message_id=int(message.message_id),
            revision=int(message.revision),
            symbol=str((result.signal or {}).get("instrument", "")),
            side=str((result.signal or {}).get("side", "")),
            size=0.0,
            entry=float((result.signal or {}).get("published_entry") or 0.0),
            stop=float((result.signal or {}).get("stop_loss") or 0.0),
            targets=[float(t) for t in ((result.signal or {}).get("take_profits") or [])],
            plan=ExitPlan(policy="none", side="", entry=0.0, initial_stop=0.0,
                          final_target=0.0, total_size=0.0, lot_step=0.01, min_lot=0.01),
            state=STATE_BLOCKED,
            note=reason,
        )
        self.ledger.open_trade(trade.to_row())
        self._transition(trade, "spec", STATE_BLOCKED, reason)
        self._save(trade)
        self._notify(trade.trade_id, "blocked", f"[BLOCKED] {reason}")
        return {"executed": False, "trade_id": trade_id, "reason": reason,
                "state": STATE_BLOCKED}

    def _submit_validated(self, trade: ManagedTrade) -> dict:
        """Carry a validated-but-unsubmitted trade through entry.

        ``execute`` leaves a trade in ``validated`` between opening its ledger
        row and sending the order. A restart in that window used to leave the
        row there for good: the management pass walked only accepted and open
        trades, so the signal was recorded and then never acted on, with
        nothing in the ledger saying so.

        The guards run again here, against a quote read now, because the
        market the signal was sized against is gone by the time this runs.
        """
        try:
            spec = self.broker.spec()
        except Exception as exc:
            return self._guard_blocked(
                trade, "the broker specification could not be read, so the "
                       f"order cannot be verified: {type(exc).__name__}: {exc}")
        blocked = self._pre_trade_check(trade, spec)
        if blocked is not None:
            return blocked
        self._notify(trade.trade_id, "signal",
                     f"[SIGNAL] {trade.side.upper()} {trade.symbol} market "
                     f"{trade.size:g} lot; SL {trade.stop:g}, final TP "
                     f"{trade.plan.final_target:g}. "
                     f"Plan: {trade.plan.description()}")
        return self.submit(trade)

    def submit(self, trade: ManagedTrade) -> dict:
        """Send the entry order, unless the broker already knows about it.

        Serialised by :attr:`_submit_lock`. A trade can be reached by the
        listener (a new signal) and by the management pass (a trade left
        unsubmitted by an earlier restart) at the same moment, and the
        "already has this order?" check is only safe if the two cannot run it
        concurrently.
        """
        with self._submit_lock:
            return self._submit_order(trade)

    def _submit_order(self, trade: ManagedTrade) -> dict:
        existing = self._existing_order(trade.trade_id)
        if existing is ORDERS_UNREADABLE:
            # Nothing is sent, and the trade is left exactly as it was so the
            # management pass retries it on the next tick. Reading a failed
            # order lookup as "no order" would place a second order for a trade
            # the broker already has.
            return {"error": True, "retry": True, "trade_id": trade.trade_id,
                    "reason": "the broker's orders could not be read, so it is "
                              "unknown whether this trade already has an order; "
                              "nothing was sent"}
        if existing is not None:
            self.log(f"trade {trade.trade_id}: the broker already has order "
                     f"{existing.id}; not resubmitting")
            trade.broker_order_id = existing.id
            self._transition(trade, "reconcile", "already_submitted",
                             f"order {existing.id} already exists at the broker")
            self._save(trade)
            reconciled = self.reconcile_trade(trade)
            unreadable = (reconciled.get("unreadable")
                          or (reconciled.get("stopped")
                              and "could not be read" in str(reconciled.get("reason", ""))))
            if unreadable:
                # The broker's history is needed to say what happened to the
                # order. Nothing is sent while that answer is unknown.
                return {"error": True, "retry": True, "trade_id": trade.trade_id,
                        "reason": "the broker's orders could not be read, so it is "
                                  "unknown whether this trade already has an order; "
                                  "nothing was sent"}
            return reconciled

        trade.state = STATE_SUBMITTED
        self._transition(trade, "submit", STATE_SUBMITTED,
                         f"market {trade.size:g} lot {trade.side} with SL "
                         f"{trade.stop:g} and TP {trade.plan.final_target:g}")
        self._save(trade)

        try:
            ack: OrderAck = self.broker.place_market(
                qty=trade.size,
                side=trade.side,
                stop_loss=trade.stop,
                take_profit=trade.plan.final_target,
                strategy_id=trade.trade_id,
            )
        except (BrokerRefused, BrokerError) as exc:
            trade.state = STATE_REJECTED
            trade.note = str(exc)
            self._transition(trade, "submit", STATE_REJECTED, str(exc))
            self._save(trade)
            self._notify(trade.trade_id, "rejected", f"[REJECTED] {exc}")
            return {"executed": False, "trade_id": trade.trade_id, "reason": str(exc),
                    "state": STATE_REJECTED}

        if not ack.accepted or ack.order_id is None:
            trade.state = STATE_REJECTED
            trade.note = ack.detail
            self._transition(trade, "submit", STATE_REJECTED, ack.detail,
                             payload={"request": ack.request})
            self._save(trade)
            self._notify(trade.trade_id, "rejected", f"[REJECTED] {ack.detail}")
            return {"executed": False, "trade_id": trade.trade_id, "reason": ack.detail,
                    "state": STATE_REJECTED}

        trade.broker_order_id = ack.order_id
        trade.state = STATE_ACCEPTED
        # Remember the order in-process so the next submission does not pay
        # for a broker history read. The cache starts empty after a restart,
        # which is exactly when history is needed to rebuild it.
        self._known_orders[trade.trade_id] = SimpleNamespace(id=ack.order_id)
        # The order is real now; the breaker write that was held off the hot
        # path can happen without delaying the broker ack.
        self._commit_risk_state(trade)
        self._transition(trade, "accept", STATE_ACCEPTED,
                         f"the broker accepted order {ack.order_id}",
                         payload={"request": ack.request})
        self._save(trade)
        self._notify(trade.trade_id, "accepted",
                     f"[ACCEPTED] TradeLocker (demo) accepted order {ack.order_id}: "
                     f"{trade.side.upper()} {trade.symbol} {trade.size:g} lot, "
                     f"SL {trade.stop:g}, TP {trade.plan.final_target:g}. "
                     "Awaiting the fill confirmation.")
        return {"executed": True, "trade_id": trade.trade_id, "order_id": ack.order_id,
                "state": trade.state}

    # -- announced exits --------------------------------------------------

    def apply_exit_announcement(self, result: PipelineResult,
                                message: MessageEnvelope) -> dict:
        """Copy a "Tp N hit, +X pip" announcement onto an open trade.

        The free channel gives no symbol, side or message link with its exit
        announcements. The pip value is the fingerprint: ten pips per point,
        measured from the trader's published entry to the target he says has
        hit. The archive matched 170 of 187 announcements that way, so an
        ambiguous or unknown value is refused rather than guessed.
        """
        if not self.copy_exits:
            return {"executed": False, "reason": "exit copying is disabled"}
        signal = result.signal or {}
        legs = [int(item) for item in (signal.get("legs") or [])]
        pips = float(signal.get("pips") or 0.0)
        if not legs or pips <= 0:
            return {"executed": False,
                    "reason": "the announcement has no target leg or pip fingerprint"}

        with self._management_lock:
            trade = self._match_announcement(legs, pips, message)
            if trade is None:
                return {"executed": False,
                        "reason": "no open trade matched the announced pip fingerprint"}
            position = self._position_for(trade.trade_id)
            if position is POSITIONS_UNREADABLE:
                return {"error": True, "trade_id": trade.trade_id,
                        "reason": "the broker's positions could not be read"}
            if position is None:
                return {"executed": False, "trade_id": trade.trade_id,
                        "reason": "the matched trade no longer has a live position"}
            try:
                quote = self.broker.quote()
            except BrokerError as exc:
                return {"error": True, "trade_id": trade.trade_id,
                        "reason": f"the broker's quote could not be read: {exc}"}
            unusable = quote_problem(quote)
            if unusable is not None:
                return {"error": True, "trade_id": trade.trade_id, "reason": unusable}

            plan = self._announcement_plan(trade)
            if plan is None:
                return self._stop_management(
                    trade,
                    "the announced exit could not be matched to this trade's "
                    "target ladder; automatic management stops for review")
            trade.plan = plan
            legs_done = self._legs_done_for_quantity(plan, float(position.qty))
            if legs_done < 0:
                return self._stop_management(
                    trade,
                    f"the position holds {position.qty:g} lots, which matches no "
                    "step of the announced exit ladder; automatic management stops")
            trade.legs_done = legs_done

            last = max(legs)
            if last > len(plan.legs):
                return {"executed": False, "trade_id": trade.trade_id,
                        "reason": f"the announcement names TP{last}, but this trade "
                                  f"has only {len(plan.legs)} target(s)"}
            self._transition(
                trade, f"tp{last}", "announcement_matched",
                f"the trader announced TP{last} at {pips:g} pips; this trade's "
                f"TP{last} is {self._target_pips(trade, last):g} pips from his "
                "published entry",
                payload={"legs": legs, "announced_pips": pips,
                         "message_id": message.message_id})
            self._save(trade)

            closed: list[str] = []
            # Catch up on any earlier legs the channel announced while we were
            # not watching. The final leg is the attached broker target and is
            # never sent as a manager close.
            while (trade.legs_done < last
                   and plan.legs[trade.legs_done].action == ACTION_CLOSE):
                leg = plan.legs[trade.legs_done]
                outcome = self._close_announced_leg(
                    trade, leg, position, quote, pips, message)
                if not outcome.get("ok"):
                    return outcome
                closed.append(leg.label)
                trade = outcome.get("trade") or trade
                position = outcome.get("position") or position
                if trade.management_stopped or position is None:
                    break

            # The final leg is closed by the broker's attached target. The
            # announcement proves the price got there; it does not license a
            # second market close racing the broker's own order.
            if last == len(plan.legs) and plan.legs[-1].action == ACTION_BROKER_TARGET:
                leg = plan.legs[-1]
                self._transition(
                    trade, leg.label, "target_reached",
                    f"the trader announced TP{last} at {pips:g} pips; the broker's "
                    "attached take profit closes the remainder")
                self._save(trade)
                self._notify(trade.trade_id, f"exit:{leg.label}",
                             f"[EXIT COPIED] {trade.symbol} TP{last} was announced at "
                             f"{pips:g} pips. The attached broker target closes the "
                             "remainder; the manager sends no second close.")
            self._save(trade)
            return {"executed": True, "trade_id": trade.trade_id,
                    "matched_pips": pips, "closed_legs": closed,
                    "announced_leg": last}

    def _parse_time(self, value: Any) -> datetime | None:
        if value is None:
            return None
        if isinstance(value, datetime):
            return as_utc(value)
        try:
            return as_utc(datetime.fromisoformat(str(value)))
        except (TypeError, ValueError):
            return None

    def _ordered_targets(self, trade: ManagedTrade) -> list[float]:
        ordered = sorted(float(item) for item in trade.targets)
        return list(reversed(ordered)) if trade.side == "sell" else ordered

    def _target_pips(self, trade: ManagedTrade, leg_number: int) -> float:
        ordered = self._ordered_targets(trade)
        if leg_number < 1 or leg_number > len(ordered):
            return 0.0
        return abs(ordered[leg_number - 1] - float(trade.entry)) * PIPS_PER_POINT

    def _match_announcement(self, legs: list[int], pips: float,
                            message: MessageEnvelope) -> ManagedTrade | None:
        """Find the one open trade whose target distance equals the pip value."""
        stamp = self._parse_time(message.posted_at) or self._parse_time(message.received_at)
        if stamp is None:
            stamp = datetime.now(timezone.utc)
        candidates: list[tuple[float, float, ManagedTrade]] = []
        for row in self.ledger.list_trades(states=ACTIVE_STATES):
            trade = ManagedTrade.from_row(row)
            if trade is None or trade.management_stopped:
                continue
            created = self._parse_time(trade.created_at)
            # An announcement posted before this trade existed cannot belong to
            # it; that is the usual false match when the channel re-posts an old
            # result as a new message.
            if created is not None and created > stamp + timedelta(seconds=30):
                continue
            age = max(0.0, (stamp - created).total_seconds()) if created else 1e12
            expected = self._target_pips(trade, max(legs))
            if expected <= 0:
                continue
            difference = abs(expected - pips)
            if difference <= self.announcement_tolerance_pips:
                candidates.append((difference, age, trade))
        if not candidates:
            return None
        # Closest pip distance wins. On an exact tie the OLDEST open trade
        # wins: the trader works his calls in order, so the first one whose
        # target was due is the likeliest referent. The shadow observer uses
        # the same rule - if the copier and the measurement ever attributed
        # the same announcement to different trades, the weekly decision
        # would be built on mismatched data.
        candidates.sort(key=lambda item: (item[0], -item[1]))
        if len(candidates) > 1:
            self.log(f"announcement of {pips:g} pips matched {len(candidates)} open "
                     "trades; using the closest target distance")
        return candidates[0][2]

    def _announcement_plan(self, trade: ManagedTrade) -> ExitPlan | None:
        """Ladder geometry for an announced exit, from the trade's own targets.

        The stored plan may be ``hold_to_final``, which has no closable first
        leg. An announcement supplies the missing exit instruction, so the
        trade is moved onto the earlier take-profit-in-thirds plan built from
        exactly the same published geometry. No new policy is invented here.
        """
        try:
            return build_exit_plan(
                side=trade.side, entry=trade.entry, stop=trade.stop,
                targets=list(trade.targets), size=trade.size,
                lot_step=trade.plan.lot_step, min_lot=trade.plan.min_lot,
                policy=POLICY_LADDER)
        except (LadderError, ValueError, TypeError):
            return None

    def _legs_done_for_quantity(self, plan: ExitPlan, quantity: float) -> int:
        """Map the broker's live quantity onto the announced ladder."""
        if abs(quantity - plan.total_size) <= 1e-6:
            return 0
        for index, leg in enumerate(plan.legs):
            if abs(quantity - leg.expected_remaining_after) <= 1e-6:
                return index + 1
        return -1

    def _close_announced_leg(self, trade: ManagedTrade, leg: ExitLeg,
                             position: BrokerPosition, quote, pips: float,
                             message: MessageEnvelope) -> dict:
        """Close one ladder step because the trader announced it."""
        if leg.action != ACTION_CLOSE or leg.quantity <= 0:
            return {"ok": False, "trade_id": trade.trade_id,
                    "reason": f"the announced {leg.label} does not close a quantity"}

        remaining = float(position.qty)
        if remaining + 1e-9 < leg.quantity:
            return self._stop_management(
                trade,
                f"the position holds {remaining:g} lots but the {leg.label} step "
                f"expects to close {leg.quantity:g}; the ladder no longer matches "
                "the broker")
        if leg.quantity + 1e-9 < trade.plan.min_lot:
            return self._stop_management(
                trade,
                f"closing {leg.quantity:g} lots at {leg.label} would be below the "
                f"broker's minimum of {trade.plan.min_lot:g}")

        try:
            ok = self.broker.close_quantity(position_id=position.id, qty=leg.quantity)
        except BrokerError as exc:
            self._transition(trade, leg.label, "close_failed", str(exc))
            self._save(trade)
            return {"error": True, "trade_id": trade.trade_id, "detail": str(exc)}
        if not ok:
            self._transition(trade, leg.label, "close_failed",
                             f"the broker refused to close {leg.quantity:g} lots")
            self._save(trade)
            return {"error": True, "trade_id": trade.trade_id}

        after = self._position_for(trade.trade_id)
        if after is POSITIONS_UNREADABLE:
            self._transition(trade, leg.label, "close_unverified",
                             "the positions could not be read after the announced close")
            self._save(trade)
            return {"error": True, "trade_id": trade.trade_id}
        if after is not None and after.qty > remaining - leg.quantity + 1e-6:
            self._transition(trade, leg.label, "close_unverified",
                             f"the position still shows {after.qty:g} lots after "
                             f"closing {leg.quantity:g}")
            self._save(trade)
            return {"error": True, "trade_id": trade.trade_id}

        trade.legs_done = max(trade.legs_done, self._leg_index(trade, leg) + 1)
        trade.state = STATE_PARTIAL if after is not None else STATE_CLOSED
        self._transition(
            trade, leg.label, "announcement_closed",
            f"the trader announced {leg.label} at {pips:g} pips; closed "
            f"{leg.quantity:g} lot(s). Message {message.message_id}.",
            payload={"closed_qty": leg.quantity, "target": leg.target,
                     "announced_pips": pips})
        stop_result = self._apply_stop(trade, leg, after or position, quote, notify=False)
        self._save(trade)
        self._notify(
            trade.trade_id, f"exit:{leg.label}",
            f"[EXIT COPIED] The trader announced {leg.label.upper()} at {pips:g} pips. "
            f"Closed {leg.quantity:g} lot(s) of {trade.symbol} at {leg.target:g}; "
            f"the remaining position is {'OPEN' if after is not None else 'closed'} "
            f"and the broker-side stop is at {trade.current_stop:g} "
            f"({self._risk_text(trade, trade.current_stop)} at risk).")
        if after is None:
            finished = self._finish(trade, reason="the announced exit closed the position")
            return {"ok": True, "trade": ManagedTrade.from_row(
                self.ledger.get_trade(trade.trade_id)) or trade,
                "position": None, "closed": finished.get("closed")}
        return {"ok": True, "trade": trade, "position": after,
                "stop": stop_result}

    def _existing_order(self, trade_id: str, *, allow_cache: bool = True):
        """The broker's order for this trade, if it already has one.

        ``None`` is an answer: the broker was read and holds no order for this
        trade. ``ORDERS_UNREADABLE`` is not an answer, and no caller may treat
        it as one.

        The in-process cache is for the submission hot path only. Fill
        confirmation and reconciliation ask about a position that is no longer
        there, where only the broker's history can say what filled it.
        """
        known = self._known_orders.get(trade_id)
        if allow_cache and known is not None:
            return known
        try:
            orders = self.broker.orders(history=True)
        except BrokerError as exc:
            self.log(f"could not read the broker's orders: {exc}")
            return ORDERS_UNREADABLE
        for order in orders:
            if order.strategy_id == trade_id:
                # Rebuilt after a restart, when the in-process cache is empty.
                self._known_orders[trade_id] = order
                return order
        return None

    def _observed_close(self, trade: ManagedTrade) -> dict | None:
        """Read the broker's own record of what closed the position.

        When the position is gone, the history shows the protective order that
        filled: a stop or a limit carrying the position id and a fill price.
        The first live trade closed with only "the broker's attached target or
        stop took it" in the note - the operator could not tell a win from a
        loss without opening the dashboard.

        This is observation only. Any failure returns ``None`` and the trade
        still finishes with the generic reason; a close is never held hostage
        to a read.
        """
        if not trade.broker_position_id:
            return None
        try:
            history = self.broker.orders(history=True)
        except BrokerError as exc:
            self.log(f"could not read the order history for the close: {exc}")
            return None
        candidates = [order for order in history
                      if order.position_id == trade.broker_position_id
                      and order.type in ("stop", "limit")
                      and (order.avg_price or 0) > 0
                      and (order.filled_qty or 0) > 0]
        if not candidates:
            return None
        epoch = datetime.min.replace(tzinfo=timezone.utc)
        candidates.sort(key=lambda o: (o.created_at or epoch, o.id))
        last = candidates[-1]
        return {"price": float(last.avg_price),
                "kind": "stop" if last.type == "stop" else "target"}

    def _position_for(self, trade_id: str):
        """The broker's position for this trade, or ``POSITIONS_UNREADABLE``.

        ``None`` is an answer - the broker was read and there is no position.
        A read failure is not an answer, and is returned as itself so no caller
        can mistake it for one.
        """
        try:
            positions = self.broker.positions()
        except BrokerRateLimited:
            # Not "unreadable": the call was refused before it left the
            # process, so there is nothing to report about the trade.
            raise
        except BrokerError as exc:
            self.log(f"could not read the broker's positions: {exc}")
            return POSITIONS_UNREADABLE
        for position in positions:
            if position.strategy_id == trade_id:
                return position
        return None

    # -- fill confirmation -------------------------------------------------

    def confirm_fill(self, trade: ManagedTrade) -> dict:
        """Record the fill once the broker shows the position.

        The position, not the order, is the proof: an accepted order that
        never filled is not a trade.
        """
        if trade.state == STATE_OPEN and trade.broker_position_id:
            # Already confirmed on an earlier pass. Re-running would write a
            # duplicate fill transition and resend the [FILLED] notification
            # every management cycle; the first confirmation is the record.
            return {"filled": True, "trade_id": trade.trade_id,
                    "position_id": trade.broker_position_id}
        position = self._position_for(trade.trade_id)
        if position is POSITIONS_UNREADABLE or position is None:
            # An unreadable position list still leaves the order feed as
            # evidence: a filled order is a fill. It is not evidence of a
            # *close*, which is why nothing is finished here.
            order = self._existing_order(trade.trade_id, allow_cache=False)
            if (order is not None and not isinstance(order, _Unreadable)
                    and order.is_filled and order.avg_price):
                trade.fill_price = float(order.avg_price)
                trade.broker_position_id = order.position_id
            else:
                return {"filled": False, "trade_id": trade.trade_id}
        else:
            average = float(position.avg_price or 0.0)
            # ``or trade.entry`` treated a genuine 0.0 as missing and recorded
            # the published entry as the fill price. Only a non-positive
            # average is actually absent.
            trade.fill_price = average if average > 0 else float(trade.entry)
            trade.broker_position_id = position.id

        trade.state = STATE_OPEN
        self._transition(trade, "fill", STATE_OPEN,
                         f"position {trade.broker_position_id} open at {trade.fill_price:g}",
                         payload={"position_id": trade.broker_position_id,
                                  "fill_price": trade.fill_price})
        self._save(trade)
        self._notify(trade.trade_id, "filled",
                     f"[FILLED] TradeLocker (demo) confirms position "
                     f"{trade.broker_position_id}: {trade.side.upper()} "
                     f"{trade.symbol} {trade.size:g} lot at {trade.fill_price:g}. "
                     f"Broker stop {trade.stop:g}, broker target "
                     f"{trade.plan.final_target:g}. Plan: {trade.plan.description()}")

        # The plan was built from the published entry, and the fill can be
        # worse than that. Under the confirmed policy a fill beyond the first
        # target is harmless - the position is held to the final one anyway -
        # but a fill already at the final target leaves nothing to manage. That
        # is not a reason to rewrite the policy, so the trade is flagged and
        # left protected by the stop and target at the broker.
        blocked = self._fill_beyond_final_target(trade)
        if blocked is not None:
            return blocked

        # The gate ran against a quote; the fill is what we actually paid, and
        # the whole edge of the trade is the distance from that fill to the
        # final target. Recorded, not acted on: see the method.
        self._flag_fill_below_gate(trade)

        return {"filled": True, "trade_id": trade.trade_id,
                "position_id": trade.broker_position_id}

    def _fill_beyond_final_target(self, trade: ManagedTrade) -> dict | None:
        """Refuse a trade whose fill already passed the target it exists to reach.

        Under the confirmed policy the intermediate targets are not exits, so a
        fill beyond the *first* target is not a problem: the position is being
        held to the final one anyway, and the stop move fires on the first
        observation. What cannot be managed is a fill already at or beyond the
        final target, because there is then no move left to capture and the
        "stop to the first target" step would have nothing sensible to do.
        """
        if not trade.plan.legs or trade.fill_price is None:
            return None
        final = trade.plan.final_target
        if final <= 0:
            return None
        passed = (trade.fill_price >= final if trade.side == "buy"
                  else trade.fill_price <= final)
        if not passed:
            return None
        slipped = abs(trade.fill_price - (trade.entry or trade.fill_price))
        return self._stop_management(
            trade,
            f"the fill at {trade.fill_price:g} is already at or beyond the final "
            f"target {final:g} (published entry {trade.entry:g}, slippage "
            f"{slipped:g}); there is no move left to capture, so automatic "
            "management did not start. The broker-side stop and target are still "
            "in place")

    # -- management --------------------------------------------------------

    def manage(self) -> dict:
        """Run one management pass over every open trade."""
        summary = {"considered": 0, "closed": 0, "partial": 0, "stops_moved": 0,
                   "stopped": 0, "pending_fill": 0, "errors": 0,
                   "rate_limited": False}
        for row in self.ledger.list_trades(states=(STATE_VALIDATED, STATE_SUBMITTED,
                                                   STATE_ACCEPTED, STATE_OPEN,
                                                   STATE_PARTIAL)):
            trade = ManagedTrade.from_row(row)
            if trade is None:
                continue
            summary["considered"] += 1
            try:
                if trade.state == STATE_VALIDATED:
                    # A trade opened but never submitted: the window between
                    # open_trade and place_market, which a restart can leave
                    # behind. It used to be permanent, because this pass walked
                    # only accepted and open trades, so the signal was recorded
                    # and then never acted on.
                    outcome = self._submit_validated(trade)
                elif trade.state == STATE_SUBMITTED:
                    # Interrupted between recording the submission and the
                    # broker's acknowledgement. Reconcile rather than manage:
                    # the broker may already hold the position, and managing it
                    # as if it were open would move a stop on a position this
                    # process has not confirmed.
                    outcome = self.reconcile_trade(trade)
                else:
                    if trade.state in (STATE_OPEN, STATE_PARTIAL):
                        # The fill is already confirmed. Routing an open trade
                        # through _confirm_or_wait re-recorded the fill and
                        # re-sent the [FILLED] notification on every pass -
                        # forty-odd duplicate alerts on the first live trade -
                        # because confirm_fill had no memory of having run.
                        # An open trade goes straight to management.
                        outcome = self.manage_trade(trade)
                    else:
                        outcome = self._confirm_or_wait(trade)
                        if outcome is None:
                            trade = ManagedTrade.from_row(
                                self.ledger.get_trade(trade.trade_id)) or trade
                            outcome = self.manage_trade(trade)
                        elif outcome.get("waiting"):
                            summary["pending_fill"] += 1
            except BrokerRateLimited as exc:
                # The refusal is aimed at this process, not at this trade: the
                # next trade would be refused identically, so the pass stops
                # here rather than asking again per position. Nothing is lost -
                # every open position still carries its stop and target at the
                # broker - and the trade is not counted as an error, because
                # nothing about it failed.
                summary["rate_limited"] = True
                self._report_rate_limit(exc)
                break
            except Exception as exc:
                summary["errors"] += 1
                self.log(f"management error for {trade.trade_id}: "
                         f"{type(exc).__name__}: {exc}")
                continue
            if outcome.get("error"):
                summary["errors"] += 1
            elif outcome.get("closed"):
                summary["closed"] += 1
            elif outcome.get("stop_moved"):
                summary["stops_moved"] += 1
            elif outcome.get("partial"):
                summary["partial"] += 1
            elif outcome.get("stopped"):
                summary["stopped"] += 1
        summary["review_resolved"] = self._resolve_closed_reviews()
        return summary

    def _report_rate_limit(self, exc: BaseException) -> None:
        """Say that the broker is throttling us, at most once a minute.

        An open breaker refuses every call for up to five minutes. Reporting
        that on every five-second pass produces sixty lines about a position
        that is still correctly protected by its attached stop, and buries the
        one line that tells the operator what is happening.
        """
        now = time.monotonic()
        if now - self._rate_limit_logged_at < RATE_LIMIT_LOG_EVERY_S:
            return
        self._rate_limit_logged_at = now
        self.log("the broker is throttling this process; management is paused "
                 f"until it clears: {exc}")

    def _resolve_closed_reviews(self) -> int:
        """Close review trades whose position the broker no longer holds.

        A trade flagged for a human is not managed, but it is not frozen
        either. If the position is gone the trade is over, and leaving it open
        occupies the open-position allowance for ever: ``POSITION_STATES``
        includes review, and nothing else ever moves a review trade out of it.

        That is not hypothetical. The 2026-12-02 review trade outlived its
        position and every later signal was blocked with "1 positions are
        already open and the limit is 1" while the account held none.

        Management stays stopped - nothing here moves a stop or places an
        order. It records that the position is gone, which the broker has
        already published. An unreadable position feed is not "gone", so a
        failed read leaves the trade exactly where it is.
        """
        resolved = 0
        for row in self.ledger.list_trades(states=(STATE_REVIEW,)):
            trade = ManagedTrade.from_row(row)
            if trade is None:
                continue
            if not trade.broker_position_id:
                # Never filled. An order may still be live at the broker, which
                # is exactly what a human is being asked to check; there is no
                # position whose disappearance could settle it.
                continue
            if self._position_for(trade.trade_id) is not None:
                continue
            self._finish(
                trade,
                reason=("the position closed at the broker while the trade was "
                        "waiting for review"),
                close=self._observed_close(trade))
            resolved += 1
        return resolved

    def _confirm_or_wait(self, trade: ManagedTrade) -> dict | None:
        """Confirm an accepted order's fill, or report that it is still waiting.

        Returns ``None`` once the order has filled and management should
        continue, and an outcome otherwise: ``waiting``, expired, stopped or
        closed.

        This is shared by ``manage`` and ``manage_trade`` because the deployed
        loop used to inline a version of it that counted the pending fill and
        then ``continue``d - skipping the fill-window check entirely. An order
        the broker never filled therefore stayed ``accepted`` forever, and
        because ``ACTIVE_STATES`` includes ``accepted`` it counted as an open
        position and blocked every later signal.
        """
        filled = self.confirm_fill(trade)
        if filled.get("stopped") or filled.get("closed"):
            return filled
        if filled.get("filled"):
            return None
        if self._fill_window_expired(trade):
            return self._stop_management(
                trade,
                "the order was accepted but no position appeared within "
                f"{self.fill_timeout_s:g}s; the trade needs review")
        return {"waiting": True, "trade_id": trade.trade_id,
                "reason": "awaiting the fill confirmation"}

    def manage_trade(self, trade: ManagedTrade) -> dict:
        """Advance one open trade by at most one ladder step.

        Serialised with the announcement path: both can close the same leg.
        """
        with self._management_lock:
            return self._manage_trade(trade)

    def _manage_trade(self, trade: ManagedTrade) -> dict:
        """The management pass itself. Callers must hold ``_management_lock``."""
        if trade.management_stopped:
            return {"stopped": True, "trade_id": trade.trade_id}

        # A pause stops management as well as entries. An operator who pauses
        # is intervening by hand, and having this loop move stops underneath
        # them is the opposite of what they asked for. The position is still
        # protected by the stop and target attached at the broker.
        try:
            control = self.ledger.control()
        except Exception as exc:
            # Unlike an entry, management is risk-reducing work, so a control
            # read that fails does not stop it. The failure is logged instead.
            self.log(f"could not read the pause switch: {type(exc).__name__}: {exc}")
            control = None
        if control is not None and control.get("paused"):
            return {"paused": True, "trade_id": trade.trade_id,
                    "reason": control.get("reason") or "execution is paused"}

        # An accepted order that has not filled is not a position yet. Calling
        # it closed would lose the trade; it is confirmed instead, and only
        # abandoned once the fill window has passed.
        if trade.state == STATE_ACCEPTED:
            outcome = self._confirm_or_wait(trade)
            if outcome is not None:
                return outcome
            trade = ManagedTrade.from_row(self.ledger.get_trade(trade.trade_id)) or trade

        position = self._position_for(trade.trade_id)
        if position is POSITIONS_UNREADABLE:
            # The trade is left exactly as it is: still open in the ledger, still
            # protected by the stop and target attached at the broker. Closing it
            # here would abandon a live position and tell the operator it was
            # over. The next pass asks again.
            return {"error": True, "trade_id": trade.trade_id,
                    "reason": "the broker's positions could not be read; the trade "
                              "is left open and retried on the next pass"}
        if position is None:
            # The position is gone. Which leg took it out matters: a position
            # that closed before any step ran was taken out by the broker's
            # own attached target or stop, not by this manager, and the
            # record must say so rather than implying the ladder completed.
            close = self._observed_close(trade)
            if trade.legs_done == 0:
                reason = ("the position closed at the broker before any ladder "
                          "step ran; the broker's attached target or stop took it")
            else:
                reason = (f"the position closed at the broker after "
                          f"{trade.legs_done} ladder step(s); the remainder was "
                          "taken by the stop or target attached at the broker, "
                          "not by this manager")
            return self._finish(trade, reason=reason, close=close)

        # The broker's quantity is the truth about what has already closed. A
        # close whose confirming read failed leaves the ledger behind, and
        # without this the retry would close the same step a second time.
        reconciled = self._reconcile_legs(trade, position)
        if reconciled is not None:
            trade = reconciled

        try:
            quote = self.broker.quote()
        except BrokerRateLimited:
            raise
        except BrokerError as exc:
            # Not a failure of the trade: the position is still protected by
            # the stop and target attached at the broker, and the next pass
            # asks again.
            return {"error": True, "trade_id": trade.trade_id,
                    "reason": f"the broker's quote could not be read: {exc}"}
        unusable = quote_problem(quote)
        if unusable is not None:
            # The quote drives which target is reached and which side of the
            # market a stop move is compared against, so a crossed book here
            # would decide the ladder from broken prices.
            return {"error": True, "trade_id": trade.trade_id,
                    "reason": unusable}

        # A leg's stop move can be refused - the price can move between the
        # close and the modification, which puts breakeven on the wrong side
        # of the market for a moment. Advancing the ladder past a stop that
        # was never applied would lose the move for good, so a pending stop is
        # retried before anything else happens. The position is still
        # protected in the meantime by the stop that is actually attached.
        pending = self._pending_stop_move(trade)
        if pending is not None:
            outcome = self._apply_stop(trade, pending, position, quote)
            if outcome.get("error"):
                return outcome
            return {"stop_moved": True, "trade_id": trade.trade_id,
                    "stop_retried": pending.label}

        # The trailing stop runs before the target ladder, because it is not
        # part of it: the plan has one leg (the final target) and the stop is
        # moved by how far the price has travelled, not by which target
        # printed. Doing it first means a trade that has already given back
        # its profit is protected on this pass rather than after a check that
        # only asks whether the final target has been reached.
        trailed = self._trail_if_due(trade, position, quote)
        if trailed is not None:
            return trailed

        leg = self._next_leg(trade)
        if leg is None:
            return self._finish(trade, reason="the ladder has no further steps")

        if not target_reached(side=trade.side, target=leg.target,
                              bid=quote.bid, ask=quote.ask):
            return {"waiting": True, "trade_id": trade.trade_id,
                    "next_target": leg.target}

        if leg.action == ACTION_STOP_MOVE:
            # The confirmed policy: price has passed the first target and the
            # position is held in full. Only the stop moves. This is a distinct
            # branch rather than a close with a zero quantity, because a close
            # of zero would be read as "close the remainder" further down.
            outcome = self._apply_stop(trade, leg, position, quote, notify=False)
            # ``stopped`` as well as ``error``: a move that would widen the risk
            # stops management rather than failing, and returning here is what
            # keeps a refused move from being recorded as applied.
            #
            # ``waiting`` and ``stop_refused`` are the same kind of answer: the
            # stop was not moved. Advancing the ladder on either would send
            # "[TP1 PASSED] the stop moved to X" about a stop that never moved,
            # and the operator reads those messages as fact.
            if (outcome.get("error") or outcome.get("stopped")
                    or outcome.get("waiting") or outcome.get("stop_refused")):
                # legs_done is deliberately not advanced, so the next pass
                # retries it; the position stays protected by the stop already
                # attached.
                return outcome
            trade.legs_done = max(trade.legs_done, self._leg_index(trade, leg) + 1)
            self._save(trade)
            self._notify(
                trade.trade_id, f"target:{leg.label}",
                f"[{leg.label.upper()} PASSED] {trade.symbol} reached {leg.target:g}. "
                f"The position is still OPEN and held in full (no quantity closed). "
                f"The broker-side stop moved to {trade.current_stop:g}, so the risk "
                f"on this trade is now {self._risk_text(trade, trade.current_stop)}. "
                f"Still waiting for the final target {trade.plan.final_target:g}.")
            return {"stop_moved": True, "trade_id": trade.trade_id,
                    "leg": leg.label, "stop": trade.current_stop,
                    "closed_qty": 0.0, **outcome}

        if leg.action == ACTION_BROKER_TARGET:
            # The final target is closed by the broker's attached take profit.
            #
            # Sending our own close here races it: two exits for one position,
            # and the loser of that race pays the spread. The manager waits for
            # the broker, and only takes the exit itself if the target has
            # plainly not filled after several passes.
            levels = self._attached_levels(position)
            if not levels.known:
                return {"error": True, "trade_id": trade.trade_id,
                        "reason": "the broker's open orders could not be read, so it "
                                  "is unknown whether the final take profit is attached"}
            if levels.take_profit is None:
                # It is missing. Put it back rather than closing on our own.
                outcome = self._ensure_final_target(trade, position)
                if outcome.get("error") or outcome.get("target_unconfirmed"):
                    return outcome
                return {"waiting": True, "trade_id": trade.trade_id,
                        "reason": "the final take profit was re-attached at the broker"}
            waits = sum(1 for item in self.ledger.transitions(trade.trade_id)
                        if item.get("stage") == leg.label
                        and item.get("status") == "target_reached")
            if waits < self.max_target_waits:
                self._transition(
                    trade, leg.label, "target_reached",
                    f"the price reached the final target {leg.target:g}; the broker's "
                    f"attached take profit closes the position, so nothing is sent")
                self._save(trade)
                return {"waiting": True, "trade_id": trade.trade_id,
                        "reason": "the broker's take profit closes the final target"}
            self._transition(
                trade, leg.label, "target_takeover",
                f"the price reached the final target {leg.target:g} but the broker's "
                f"attached take profit did not fill after {waits} passes; the "
                f"manager closes the position instead")
            self._save(trade)

        # The target is reached. Before closing anything, the live position
        # must match what the plan expects.
        remaining = float(position.qty)
        if remaining + 1e-9 < leg.quantity:
            return self._stop_management(
                trade,
                f"the position holds {remaining:g} lots but the {leg.label} step "
                f"expects to close {leg.quantity:g}; the ladder no longer matches "
                "the broker, so automatic management stops for review")

        closed_qty = leg.quantity
        if not leg.managed:
            # The final target: close whatever is left.
            closed_qty = remaining

        if closed_qty + 1e-9 < trade.plan.min_lot:
            return self._stop_management(
                trade,
                f"closing {closed_qty:g} lots would be below the broker's "
                f"minimum of {trade.plan.min_lot:g}; automatic management stops "
                "for review")

        try:
            ok = self.broker.close_quantity(position_id=position.id, qty=closed_qty)
        except BrokerError as exc:
            self._transition(trade, leg.label, "close_failed", str(exc))
            self._save(trade)
            return {"error": True, "trade_id": trade.trade_id, "detail": str(exc)}
        if not ok:
            self._transition(trade, leg.label, "close_failed",
                             f"the broker refused to close {closed_qty:g} lots")
            self._save(trade)
            return {"error": True, "trade_id": trade.trade_id}

        # Verify the close actually happened. If the positions cannot be read
        # the close is unverified, which is not the same as failed - but it is
        # certainly not "closed", so the ladder does not advance past it.
        after = self._position_for(trade.trade_id)
        if after is POSITIONS_UNREADABLE:
            self._transition(trade, leg.label, "close_unverified",
                             "the positions could not be read after the close "
                             "request; the ladder does not advance until it can")
            self._save(trade)
            return {"error": True, "trade_id": trade.trade_id}
        if after is not None and after.qty > remaining - closed_qty + 1e-6:
            self._transition(trade, leg.label, "close_unverified",
                             f"the position still shows {after.qty:g} lots after "
                             f"closing {closed_qty:g}")
            self._save(trade)
            return {"error": True, "trade_id": trade.trade_id}

        trade.legs_done = max(trade.legs_done, self._leg_index(trade, leg) + 1)
        trade.state = STATE_PARTIAL
        self._transition(trade, leg.label, "partial_closed",
                         f"closed {closed_qty:g} lots at {leg.target:g}",
                         payload={"closed_qty": closed_qty, "target": leg.target})
        self._save(trade)
        # The kind carries the leg. The notification ledger dedupes on
        # (trade, kind), so a bare "partial" made TP2's close look like a
        # repeat of TP1's and silently drop it - the live test-channel run
        # showed TP1 notified and TP2 not.
        self._notify(trade.trade_id, f"partial:{leg.label}",
                     f"[{leg.label.upper()} HIT] Closed {closed_qty:g} lot(s) of "
                     f"{trade.symbol} at {leg.target:g} "
                     f"(position {position.id}). Remaining "
                     f"{max(after.qty, 0.0) if after else 0.0:g} lot(s).")

        if after is None:
            return self._finish(trade, reason="the position closed at the target")

        stop_result = self._apply_stop(trade, leg, after, quote)
        return {"partial": True, "trade_id": trade.trade_id,
                "closed_qty": closed_qty, **stop_result}

    def _trail_if_due(self, trade: ManagedTrade, position: BrokerPosition,
                      quote) -> dict | None:
        """Ratchet the stop behind the best price, if the policy calls for it.

        Returns ``None`` when nothing moved, so the caller falls through to the
        target ladder. That is the common case: the stop only moves when the
        price makes a new extreme.

        The stop is placed a fixed distance behind the *best* price the trade
        has seen, not behind the current price. That is the difference between
        protecting a gain and chasing a loss: a stop that follows the current
        price falls with it, and this one does not.

        Nothing is moved until the trade is a set distance in profit. Before
        that the stop it was given applies, because a trade that has not yet
        earned anything has nothing to protect and tightening early only
        converts a wobble into a scratch.
        """
        if trade.plan.policy != POLICY_TRAIL_PROFIT:
            return None
        distance_r = float(self.trail_distance_r)
        if distance_r <= 0:
            return None

        fill = float(trade.fill_price or position.avg_price or 0.0)
        if fill <= 0:
            return None
        risk = abs(fill - float(trade.stop))
        if risk <= 0:
            return None

        buy = trade.side == "buy"
        # The price that would actually close the position: the bid for a
        # long, the ask for a short.
        price = float(quote.bid) if buy else float(quote.ask)

        best = trade.best_price
        if best is None:
            best = fill
        if (price > best) if buy else (price < best):
            best = price
        if trade.best_price is None or abs(float(trade.best_price) - best) > 1e-9:
            trade.best_price = best
            self._save(trade)

        achieved = (best - fill) if buy else (fill - best)
        if achieved < float(self.trail_engage_r) * risk:
            return None

        new_stop = ((best - distance_r * risk) if buy
                    else (best + distance_r * risk))
        old_stop = trade.current_stop
        if old_stop is not None:
            tighter = (new_stop > old_stop + 1e-9) if buy else (new_stop < old_stop - 1e-9)
            if not tighter:
                return None

        ok, reason = stop_move_is_risk_reducing(
            side=trade.side, old_stop=old_stop, new_stop=new_stop, price=price)
        if not ok:
            # The price moved while this pass was running, so the level is
            # momentarily on the wrong side of it. The stop that is already
            # attached still protects the position, and the next pass tries
            # again - this is not a reason to stop managing the trade.
            self.log(f"the trailing stop for {trade.trade_id} is deferred: {reason}")
            return None

        try:
            applied = self.broker.modify_position(
                position_id=position.id, stop_loss=new_stop,
                take_profit=self._final_target_of(trade))
        except BrokerError as exc:
            self.log(f"the trailing stop for {trade.trade_id} was not sent: {exc}")
            return None
        if not applied:
            confirmed, observation = self._verify_stop(trade, position, new_stop)
            if not confirmed:
                # A refusal is not proof either way, and the level that is
                # attached still protects the position. Recorded and retried
                # rather than escalated: a trailing stop is refused routinely
                # when the price is moving fast, and that is not a fault.
                self.log(f"the trailing stop for {trade.trade_id} to {new_stop:g} "
                         f"is not carried: {observation}")
                return None

        trade.current_stop = new_stop
        locked = ((new_stop - fill) if buy else (fill - new_stop)) / risk
        self._transition(
            trade, "trail", "stop_updated",
            f"the stop ratcheted to {new_stop:g} after the best price reached "
            f"{best:g}; {locked:.2f}R of the move is now locked in",
            payload={"stop": new_stop, "previous_stop": old_stop,
                     "best_price": best, "locked_r": locked})
        self._save(trade)

        # One message per half-R of locked profit. The stop can move a dozen
        # times inside a single R, and narrating each one would train the
        # operator to stop reading the alerts.
        band = int(locked * 2)
        if old_stop is None or abs(new_stop - old_stop) >= 0.5 * risk:
            self._notify(
                trade.trade_id, f"trail:{band}",
                f"[STOP TRAILED] {trade.symbol} {trade.side.upper()} {trade.size:g} "
                f"lot. Best price {best:g}, stop moved to {new_stop:g}: "
                f"{locked:.2f}R is locked in. Still open, final target "
                f"{trade.plan.final_target:g} unchanged.")
        return {"stop_moved": True, "trade_id": trade.trade_id, "trail": True,
                "stop": new_stop, "locked_r": locked}

    def _apply_stop(self, trade: ManagedTrade, leg: ExitLeg,
                    position: BrokerPosition, quote, *, notify: bool = True) -> dict:
        """Move the stop after a leg, if the policy calls for it.

        ``notify`` is off when the caller sends its own message, so one event
        produces one notification rather than two descriptions of it.
        """
        new_stop = leg.stop_after(fill_price=trade.fill_price or position.avg_price)
        if new_stop is None:
            # Nothing to move, but the final target must still be attached.
            return self._ensure_final_target(trade, position)
        if new_stop <= 0:
            return self._ensure_final_target(trade, position)

        old_stop = trade.current_stop
        fill = float(trade.fill_price or position.avg_price or 0.0)

        # A profit-locking stop must sit on the profit side of *our* fill.
        #
        # The trader's first target is on the profit side of *his* entry. We
        # enter later than he does - the channel posts a call after the move
        # has started - and when the market is already past that target, the
        # target is behind us too. Moving the stop there then arms a LOSING
        # stop a couple of points away, and the position is closed out at a
        # loss while the trader sits on the same trade in profit. That is the
        # single most expensive thing this engine used to do.
        #
        # The repair is breakeven: our own fill is the level where this trade
        # stops being a loss. It is an existing stop kind and a strictly
        # smaller loss than the stop we would otherwise arm, and it keeps the
        # position managed to the final target.
        if fill > 0:
            losing = (new_stop <= fill) if trade.side == "buy" else (new_stop >= fill)
            if losing:
                return self._repair_losing_stop(trade, leg, position, quote,
                                                old_stop, fill, new_stop,
                                                notify=notify)

        # The stop is triggered on the side that closes the position: the bid
        # for a long (a sell stop), the ask for a short (a buy stop). Comparing
        # a short's stop against the bid would accept a level the market has
        # already passed.
        reference = float(quote.ask) if trade.side == "sell" else float(quote.bid)
        ok, reason = stop_move_is_risk_reducing(
            side=trade.side, old_stop=old_stop, new_stop=new_stop, price=reference)
        if not ok:
            # Two different failures wear the same shape and need different
            # answers. A move that would widen the risk means the plan itself
            # is wrong, and a human must look. A stop that is momentarily on
            # the wrong side of the market is transient: the price moved while
            # this pass was running, and the next pass will retry it.
            if "widen" in reason:
                return self._stop_management(
                    trade, f"the {leg.label} stop move was refused: {reason}")
            return self._defer_stop(trade, leg, reason)

        # The stop and the target are sent together. A stop-only modification
        # leaves the position with a stop and no take profit - the broker
        # replaces the protective pair rather than patching one level - and the
        # repair path then asks for the target on its own, which the broker
        # refuses. That refusal stopped automatic management on the 2026-12-02
        # trade RADE-e2f2e9a3 with "the final take profit could not be
        # re-attached". One call cannot drop what it carries.
        try:
            applied = self.broker.modify_position(
                position_id=position.id, stop_loss=new_stop,
                take_profit=self._final_target_of(trade))
        except BrokerError as exc:
            return self._defer_stop(trade, leg, str(exc))
        if not applied:
            # A refusal is not proof the level did not move.
            #
            # The first live trade of the week: the broker answered "refused"
            # for the move to 3800 at 23:24:21, the position closed at 3800.01
            # eight seconds later, and the broker's own order history showed a
            # stop filled there. The move had landed. The ledger kept a stop of
            # 3820, which cannot close a short at 3800.01 - the record and the
            # account disagreed about where the risk was.
            #
            # The breakeven path has re-read the levels since 2026-12-03 for
            # the same reason. This is the same fault in the general path, and
            # the fix is the same: ask the broker what it carries.
            confirmed, observation = self._verify_stop(trade, position, new_stop)
            if confirmed:
                trade.current_stop = new_stop
                self._transition(
                    trade, leg.label, "stop_updated",
                    f"the broker refused the move to {new_stop:g} and carries it "
                    f"anyway: {observation}",
                    payload={"stop": new_stop, "previous_stop": old_stop,
                             "refused_but_applied": True})
                self._save(trade)
                if notify:
                    self._notify(
                        trade.trade_id, f"stop:{leg.label}",
                        f"[STOP MOVED] {leg.label.upper()} done: the broker "
                        f"answered the move to {new_stop:g} with a refusal but "
                        f"carries it. Recorded from the broker, not the call.")
                return self._ensure_final_target(trade, position)
            if self._position_for(trade.trade_id) is None:
                # The position went while the answer was being read. A stop we
                # asked for is the likely reason, so the ledger is brought to
                # the level that can explain the close instead of keeping one
                # that cannot.
                trade.current_stop = new_stop
                return self._finish(
                    trade,
                    reason=(f"the broker refused the {leg.label} stop move to "
                            f"{new_stop:g} and the position then closed; the "
                            f"broker's record shows the close came at that "
                            f"level"),
                    close=self._observed_close(trade))
            return self._defer_stop(
                trade, leg, f"the broker refused the stop move to {new_stop:g}")

        verified, observation = self._verify_stop(trade, position, new_stop)
        if not verified:
            # A move that was accepted and then cannot be read back because
            # the position is gone is not a deferred retry: the stop this pass
            # armed is what took the trade out. Deferring it left the 2026-12-02
            # trade RADE-22773cde with current_stop still at the original level
            # and a note saying no ladder step had run, when the step had both
            # run and closed the position.
            if self._position_for(trade.trade_id) is None:
                trade.current_stop = new_stop
                return self._finish(
                    trade,
                    reason=(f"the {leg.label} stop move to {new_stop:g} was "
                            f"accepted by the broker and the position closed on "
                            f"it before the move could be read back"),
                    close=self._observed_close(trade))
            return self._defer_stop(
                trade, leg,
                f"the stop move to {new_stop:g} was not confirmed by the broker: "
                f"{observation}")

        trade.current_stop = new_stop
        self._transition(trade, leg.label, "stop_updated",
                         f"the stop moved to {new_stop:g}",
                         payload={"stop": new_stop, "previous_stop": old_stop})
        self._save(trade)
        if notify:
            self._notify(trade.trade_id, f"stop:{leg.label}",
                         f"[STOP MOVED] {leg.label.upper()} done: the broker-side stop "
                         f"moved to {new_stop:g} on position {position.id}.")
        return self._ensure_final_target(trade, position)

    def _risk_text(self, trade: ManagedTrade, stop: float | None) -> str:
        """The dollars at risk on a trade at a given stop, for a message.

        The operator has to be able to tell, from the message alone, whether
        the trade is still a loss and by how much. A stop level on its own
        does not say that: a level below the fill is a different thing from
        the same level below the published entry.
        """
        level = stop if stop is not None else trade.stop
        fill = float(trade.fill_price or trade.entry or 0.0)
        if level is None or fill <= 0:
            return "unknown"
        try:
            units = float(self.broker.spec().contract_units_per_lot or 0.0)
        except Exception:
            units = 0.0
        if units <= 0:
            return "unknown"
        dollars = abs(float(level) - fill) * units * float(trade.size)
        return f"${dollars:.2f}"

    def _repair_losing_stop(self, trade: ManagedTrade, leg: ExitLeg,
                            position: BrokerPosition, quote,
                            old_stop: float | None, fill: float,
                            refused_stop: float, *, notify: bool = True) -> dict:
        """Replace a stop that would close the trade at a loss with breakeven.

        The level the plan wants to move the stop to is behind our fill: the
        entry was already past it when we arrived. Arming it would close the
        trade at a loss within minutes, while the trader sits on the same call
        in profit.

        Breakeven - our own fill - is the level where this trade stops being a
        loss, and it is an existing stop kind rather than a new policy. If even
        breakeven cannot be armed (the price is already on the wrong side of
        the fill), the stop that is attached stays where it is and the trade
        keeps being managed to its final target.
        """
        reference = float(quote.ask) if trade.side == "sell" else float(quote.bid)
        # Nothing to rescue when the plan asked for breakeven itself, which is
        # what every policy here does at the first target. The wording has to
        # say so: "the level is behind our fill" about a level that *is* the
        # fill is the kind of sentence that teaches an operator to stop
        # reading.
        rescued = abs(float(refused_stop) - float(fill)) > 1e-9
        ok, reason = stop_move_is_risk_reducing(
            side=trade.side, old_stop=old_stop, new_stop=fill, price=reference)
        if not ok:
            already = any(
                item.get("stage") == leg.label
                and item.get("status") == "stop_move_refused"
                for item in self.ledger.transitions(trade.trade_id))
            if rescued:
                detail = (
                    f"the {leg.label} stop to {refused_stop:g} was refused: that "
                    f"level is behind our fill of {fill:g} and would have closed "
                    f"the trade at a loss. Breakeven is not armable either "
                    f"({reason}). The stop stays at {old_stop:g} and the position "
                    f"is still managed to the final target "
                    f"{trade.plan.final_target:g}.")
            else:
                detail = (
                    f"the {leg.label} stop could not be moved to breakeven "
                    f"{fill:g}: {reason}. The stop stays at {old_stop:g} and the "
                    f"position is still managed to the final target "
                    f"{trade.plan.final_target:g}.")
            if not already:
                self._transition(trade, leg.label, "stop_move_refused", detail)
                self._save(trade)
                self.log(f"trade {trade.trade_id}: {detail}")
                self._notify(
                    trade.trade_id, f"stop:{leg.label}",
                    f"[STOP NOT MOVED] {leg.label.upper()} passed, but the stop "
                    f"stays at {old_stop:g}: the level the plan wants ({refused_stop:g}) "
                    f"is behind our fill of {fill:g}, and breakeven is not armable "
                    f"({reason}). The position is still OPEN and is still managed "
                    f"to the final target {trade.plan.final_target:g}.")
            return {"stop_refused": True, "trade_id": trade.trade_id,
                    "leg": leg.label, "stop": old_stop, "reason": reason}

        # Breakeven is only a level, and a level inside the spread is not a
        # stop. For a long the position is marked at the bid, so a stop at the
        # fill - which is the ask - is already through the market by one
        # spread; arming it there means the next tick closes the trade. That
        # is exactly what happened to 19617: filled 3662.91, the breakeven
        # stop was refused at that level, and the position was closed at
        # 3662.77 seventy seconds later while the trader's call ran to TP3.
        # Waiting for room is the difference between a stop and a market exit.
        buffer = self._stop_buffer(quote)
        room = (reference - fill) if trade.side == "buy" else (fill - reference)
        level = fill
        if buffer > 0 and room < buffer:
            waited = self._stop_wait_elapsed_s(trade, leg)
            if waited < self.stop_wait_s:
                return self._wait_for_breakeven_room(
                    trade, leg, fill, reference, buffer, room, waited=waited)
            # The deadline has passed and the market has not made room. Waiting
            # for ever is not protection: the trade would ride to the final
            # target on its original stop, a full 1R away. Arm one spread
            # BEHIND the fill instead - outside the spread, so the next tick
            # cannot take it, and a fraction of a point from breakeven rather
            # than a whole R. If the market later moves away, the next pass
            # tightens it to exact breakeven.
            level = (fill - buffer) if trade.side == "buy" else (fill + buffer)
            detail = (
                f"the {leg.label} stop waited {waited:.0f}s for room and the market "
                f"is still only {room:.2f} from the fill, which needs {buffer:.2f}. "
                f"Arming it one spread behind the fill at {level:g} instead of at "
                f"breakeven {fill:g}: it cannot be triggered by the spread alone, "
                f"and the position is still managed to the final target "
                f"{trade.plan.final_target:g}.")
            self._transition(trade, leg.label, "stop_armed_behind_fill", detail)
            self._save(trade)
            self.log(f"trade {trade.trade_id}: {detail}")

        try:
            applied = self.broker.modify_position(
                position_id=position.id, stop_loss=level,
                take_profit=self._final_target_of(trade))
        except BrokerError as exc:
            return self._defer_stop(trade, leg, str(exc))

        # The broker's own levels decide whether the stop is armed, not the
        # call's boolean. On 2026-12-03 09:31:55 the broker answered the
        # modification with a Cloudflare 1015 page; the SDK reported failure,
        # this logged "the broker refused the breakeven stop", and the
        # position was then closed on that very stop. A refusal that is really
        # an applied change leaves the manager blind to the stop it is now
        # exposed to, so the position is re-read before any conclusion.
        fresh = self._position_for(trade.trade_id)
        if fresh is None:
            # The position went while the move was in flight, and the stop this
            # call armed is what took it out. Falling back to the stale position
            # object would read the level we just wrote as proof that the
            # position is alive - which is RADE-22773cde over again, with the
            # ledger saying no step ran when a step closed the trade.
            trade.current_stop = level
            return self._finish(
                trade,
                reason=(f"the {leg.label} stop move to {level:g} was accepted by "
                        f"the broker and the position closed on it before the "
                        f"move could be read back"),
                close=self._observed_close(trade))
        if fresh is POSITIONS_UNREADABLE:
            fresh = position
        levels = self._attached_levels(fresh)
        tick = 0.0
        try:
            tick = float(self.broker.spec().tick_size or 0.0)
        except Exception:
            tick = 0.0
        tolerance = max(1e-6, tick)
        if not levels.known or levels.stop is None or abs(levels.stop - level) > tolerance:
            if not applied:
                return self._defer_stop(
                    trade, leg,
                    f"the broker refused the breakeven stop at {level:g}")
            # "None" is not an answer: say which of the three failures it was,
            # so the retry's log line is worth reading.
            if not levels.known:
                problem = "the broker's open orders could not be read"
            elif levels.stop is None:
                problem = (f"the broker publishes no stop order for position "
                           f"{position.id}")
            else:
                problem = f"the broker reports a stop of {levels.stop:g}"
            return self._defer_stop(
                trade, leg,
                f"the breakeven stop at {level:g} was not confirmed by the "
                f"broker: {problem}")
        applied_stop = float(levels.stop)

        trade.current_stop = applied_stop
        behind = abs(level - fill) > 1e-9
        place = ("breakeven" if not behind else
                 f"{applied_stop:g}, one spread behind breakeven {fill:g}")
        tail = (f"the position is still managed to the final target "
                f"{trade.plan.final_target:g}")
        if rescued:
            detail = (f"the {leg.label} stop to {refused_stop:g} was refused: that "
                      f"level is behind our fill of {fill:g} and would have closed "
                      f"the trade at a loss. The stop was moved to {place} "
                      f"instead, and {tail}")
            message = (f"[STOP MOVED] {leg.label.upper()}: the stop to "
                       f"{refused_stop:g} was refused - that level is behind our "
                       f"fill of {fill:g} and would have closed the trade at a "
                       f"loss. The broker-side stop was moved to {place} on "
                       f"position {position.id}.")
        else:
            detail = f"the {leg.label} stop moved to {place}, and {tail}"
            message = (f"[STOP MOVED] {leg.label.upper()} done: the broker-side "
                       f"stop moved to {place} on position {position.id}.")
        self._transition(
            trade, leg.label, "stop_moved_to_breakeven", detail,
            payload={"refused_stop": refused_stop, "breakeven_stop": applied_stop,
                     "fill_price": fill, "previous_stop": old_stop})
        self._save(trade)
        if notify:
            self._notify(
                trade.trade_id, f"stop:{leg.label}",
                f"{message} The position is still OPEN and is still managed to "
                f"the final target {trade.plan.final_target:g}.")
        return self._ensure_final_target(trade, position)

    def _stop_buffer(self, quote) -> float:
        """The smallest distance a stop may sit from the market.

        The spread is the amount the market moves against a position the
        instant it is opened, so a stop closer than that to the reference price
        is not protection: it is an exit waiting for the next tick. The tick
        size is a floor as well, because a broker will not honour a level finer
        than it quotes.

        The two ways of getting this wrong are not equally bad. Overstating it
        means the stop waits, which is safe and is now bounded by
        ``stop_wait_s``. Understating it arms a stop inside the spread, which
        is what closed 19617 seventy seconds after it filled. So the median of
        recent readings is used as a FLOOR under the current one, not as a
        replacement: a locked or crossed quote reporting a spread of zero is
        covered by the typical spread, while a genuinely wide market still
        raises the buffer.
        """
        try:
            spread = float(quote.ask) - float(quote.bid)
        except (TypeError, ValueError, AttributeError):
            spread = 0.0
        if spread > 0 and math.isfinite(spread):
            self._spreads.append(spread)
        typical = statistics.median(self._spreads) if self._spreads else 0.0
        try:
            tick = float(self.broker.spec().tick_size or 0.0)
        except Exception:
            tick = 0.0
        return max(0.0, typical, spread, tick)

    def _stop_wait_elapsed_s(self, trade: ManagedTrade, leg: ExitLeg) -> float:
        """How long this leg has been waiting for room, in seconds.

        The first ``stop_waiting`` transition is the start. Zero means this is
        the first pass that wanted to move the stop, so the deadline has not
        begun to run yet.
        """
        first: datetime | None = None
        for item in self.ledger.transitions(trade.trade_id):
            if item.get("stage") != leg.label:
                continue
            if item.get("status") != "stop_waiting":
                continue
            stamp = item.get("created_at")
            if not stamp:
                continue
            try:
                at = as_utc(datetime.fromisoformat(str(stamp).replace("Z", "+00:00")))
            except ValueError:
                continue
            if first is None or at < first:
                first = at
        if first is None:
            return 0.0
        return max(0.0, (datetime.now(timezone.utc) - first).total_seconds())

    def _wait_for_breakeven_room(self, trade: ManagedTrade, leg: ExitLeg,
                                 fill: float, reference: float,
                                 buffer: float, room: float,
                                 waited: float = 0.0) -> dict:
        """Hold a breakeven move until it cannot be triggered by the spread.

        This is a wait, not a refusal: the price is expected to move away from
        the fill, and the move is applied on the first pass where it has. It
        does not consume a stop attempt, because a refusal that is only a
        matter of distance is not the kind of failure the attempt counter is
        there to escalate.
        """
        already = any(
            item.get("stage") == leg.label and item.get("status") == "stop_waiting"
            for item in self.ledger.transitions(trade.trade_id))
        detail = (f"the {leg.label} stop to {fill:g} is not armed yet: the market "
                  f"is {room:.2f} from it and a stop needs {buffer:.2f} of room. "
                  f"Waited {waited:.0f}s of {self.stop_wait_s:.0f}s; after that it "
                  f"is armed one spread behind the fill. The stop stays at "
                  f"{trade.current_stop:g} and the position is still managed to "
                  f"the final target {trade.plan.final_target:g}.")
        if not already:
            self._transition(trade, leg.label, "stop_waiting", detail)
            self._save(trade)
            self.log(f"trade {trade.trade_id}: {detail}")
        return {"waiting": True, "trade_id": trade.trade_id, "leg": leg.label,
                "stop": trade.current_stop, "reason": detail}

    def _defer_stop(self, trade: ManagedTrade, leg: ExitLeg, reason: str) -> dict:
        """Record a refused stop move and retry it on the next pass.

        The retry is bounded: a refusal that survives many passes is not a
        race with the price, and at that point a human is asked instead of the
        loop running forever.
        """
        attempts = sum(
            1 for item in self.ledger.transitions(trade.trade_id)
            if item.get("stage") == leg.label and item.get("status") == "stop_deferred"
        ) + 1
        if attempts > self.max_stop_attempts:
            return self._stop_management(
                trade,
                f"the {leg.label} stop could not be applied after {attempts - 1} "
                f"attempts ({reason}); the position is still protected by the "
                "stop that is attached")
        self._transition(trade, leg.label, "stop_deferred",
                         f"attempt {attempts}: {reason}")
        self._save(trade)
        return {"error": True, "retry": True, "trade_id": trade.trade_id,
                "reason": reason, "attempt": attempts}

    def _final_target_of(self, trade: ManagedTrade) -> float | None:
        """The target to keep attached, or ``None`` when the plan has none.

        A stop move must carry the target with it. ``None`` means "no target
        to set", never "set the target to zero": a zero would be sent to the
        broker as a level and rejected, which is the failure this is here to
        avoid.
        """
        final = float(trade.plan.final_target or 0.0)
        return final if final > 0 else None

    def _ensure_final_target(self, trade: ManagedTrade, position: BrokerPosition) -> dict:
        """Keep the final take profit attached.

        A reduction may drop the attached target. If the position is no longer
        carrying the final target, it is put back; the position must never be
        left with a stop but no target.
        """
        attached = self._attached_levels(position)
        if not attached.known:
            # The broker's open orders could not be read. The target may well
            # be attached, so nothing is written on a guess; the next pass
            # reads again, and the broker-side target keeps protecting the
            # position in the meantime.
            return {"ok": True, "trade_id": trade.trade_id, "levels_unknown": True}
        if attached.take_profit is None and trade.plan.final_target > 0:
            try:
                ok = self.broker.modify_position(position_id=position.id,
                                                 take_profit=trade.plan.final_target)
            except BrokerError as exc:
                self._transition(trade, "target", "target_failed", str(exc))
                self._save(trade)
                return {"error": True, "trade_id": trade.trade_id}
            if ok:
                # ``True`` means the request was accepted, not that the level is
                # attached. The stop path reads the broker back; this one now
                # does too, because the whole point of the target is that it
                # protects the position when this process is not running.
                fresh = self._position_for(trade.trade_id)
                if fresh is None or fresh is POSITIONS_UNREADABLE:
                    # Unreadable is not absent. Record it and let the next pass
                    # look again rather than stopping management on a read that
                    # may simply have failed.
                    self._transition(trade, "target", "target_unconfirmed",
                                     "the final take profit was sent but could "
                                     "not be read back")
                    self._save(trade)
                    return {"target_unconfirmed": True,
                            "trade_id": trade.trade_id}
                levels = self._attached_levels(fresh)
                if (levels.known and levels.take_profit is not None
                        and abs(levels.take_profit - trade.plan.final_target) <= 1e-6):
                    self._transition(trade, "target", "target_restored",
                                     f"the final take profit "
                                     f"{trade.plan.final_target:g} was "
                                     f"re-attached and read back")
                    self._save(trade)
                    return {"target_restored": True, "trade_id": trade.trade_id}
                return self._stop_management(
                    trade,
                    "the final take profit could not be confirmed after being "
                    f"re-attached (the broker reports "
                    f"{levels.take_profit!r}, expected "
                    f"{trade.plan.final_target:g}); automatic management stops "
                    "for review")
            return self._stop_management(
                trade,
                "the final take profit could not be re-attached; automatic "
                "management stops for review")
        return {"ok": True, "trade_id": trade.trade_id}

    def _attached_levels(self, position: BrokerPosition) -> tuple:
        """The stop and target actually attached to a position, as the broker sees them.

        The broker publishes a position's protective orders in two places and
        only one of them is live. The filled entry order carries ``stopLoss``
        and ``takeProfit`` as they were *at submission*; those fields never
        change, so reading them would confirm a stop move that never happened.
        The live levels are the two orders the position points at with
        ``stopLossId`` and ``takeProfitId``, and those are open (unexecuted)
        orders: a ``stop`` order whose level is ``stopPrice``, and a ``limit``
        order whose level is ``price``.

        Unreadable means unknown, never "still where it was": a failed read
        returns ``None`` for both, so a verification built on it fails closed.
        """
        try:
            orders = {order.id: order for order in self.broker.orders(history=False)}
        except BrokerError as exc:
            self.log(f"could not read the broker's open orders: {exc}")
            return _AttachedLevels(stop=None, take_profit=None, known=False)

        stop: float | None = None
        target: float | None = None
        if position.stop_loss_id and position.stop_loss_id in orders:
            order = orders[position.stop_loss_id]
            stop = order.stop_price if order.stop_price else order.price or None
        if position.take_profit_id and position.take_profit_id in orders:
            order = orders[position.take_profit_id]
            target = order.price if order.price else order.stop_price or None
        return _AttachedLevels(stop=stop, take_profit=target, known=True)

    def _verify_stop(self, trade: ManagedTrade, position: BrokerPosition,
                     expected: float) -> tuple[bool, str]:
        """Confirm the broker really carries the stop we asked for.

        Returns the verdict and, on failure, what the broker actually reports,
        so the ledger and the notification say why rather than only that.

        The position is passed in rather than re-read: its ids are what resolve
        the level, they cannot change while a modification is in flight, and
        every REST call here costs seconds during which the price keeps moving.
        """
        if self._position_for(trade.trade_id) is None:
            return False, "the position is no longer open"
        levels = self._attached_levels(position)
        if not levels.known:
            return False, "the broker's open orders could not be read"
        if levels.stop is None:
            return False, (f"the broker publishes no stop order for position "
                           f"{position.id} (stopLossId {position.stop_loss_id})")
        if abs(levels.stop - expected) > 1e-6:
            return False, (f"the broker reports a stop of {levels.stop:g}, not "
                           f"{expected:g}")
        return True, f"the broker reports a stop of {levels.stop:g}"

    def _reconcile_legs(self, trade: ManagedTrade, position: Any) -> ManagedTrade | None:
        """Advance ``legs_done`` to what the broker's quantity already shows.

        A close that succeeded but whose confirming read failed leaves the
        ledger behind the broker. Retrying the same leg would then close the
        same step twice. The broker's quantity is the truth about what has
        closed, so the ledger is brought *forward* to match it - never backward,
        and never past the last leg.
        """
        legs = trade.plan.legs
        if not legs:
            return None

        def remaining_after(index: int) -> float:
            if index <= 0:
                return trade.plan.total_size
            return legs[index - 1].expected_remaining_after

        if position.qty >= remaining_after(trade.legs_done) - 1e-6:
            return None

        index = trade.legs_done
        while index < len(legs) and remaining_after(index) > position.qty + 1e-6:
            index += 1
        # Running off the end means the quantity matches no step of the plan;
        # leave the ledger alone rather than inventing a position in the ladder.
        if index == trade.legs_done or index >= len(legs):
            return None

        applied = legs[trade.legs_done:index]
        self._transition(
            trade, applied[0].label, "legs_reconciled",
            f"the broker's position shows {position.qty:g} lots, fewer than the "
            f"{remaining_after(trade.legs_done):g} the ledger expected after "
            f"{trade.legs_done} step(s); {len(applied)} close(s) had already "
            "taken effect without being confirmed",
            payload={"observed_qty": position.qty,
                     "expected_qty": remaining_after(trade.legs_done),
                     "legs_done": index})
        trade.legs_done = index
        trade.state = STATE_PARTIAL
        self._save(trade)
        return trade

    def _next_leg(self, trade: ManagedTrade) -> ExitLeg | None:
        index = trade.legs_done
        if index < 0 or index >= len(trade.plan.legs):
            return None
        return trade.plan.legs[index]

    def _pending_stop_move(self, trade: ManagedTrade) -> ExitLeg | None:
        """The last completed leg whose stop move has not been applied yet.

        ``legs_done`` counts closes, not stop moves. The two can diverge when
        a modification is refused, and this is what notices.
        """
        if trade.legs_done <= 0 or trade.legs_done > len(trade.plan.legs):
            return None
        leg = trade.plan.legs[trade.legs_done - 1]
        if leg.stop_after_kind == STOP_NONE:
            return None
        expected = leg.stop_after(fill_price=trade.fill_price or trade.entry)
        if expected is None or expected <= 0:
            return None
        if trade.current_stop is not None and abs(trade.current_stop - expected) <= 1e-6:
            return None
        return leg

    def _leg_index(self, trade: ManagedTrade, leg: ExitLeg) -> int:
        for index, candidate in enumerate(trade.plan.legs):
            if candidate.label == leg.label:
                return index
        return trade.legs_done

    def _stop_management(self, trade: ManagedTrade, reason: str) -> dict:
        """Stop managing a trade automatically and ask for a human."""
        trade.management_stopped = True
        trade.state = STATE_REVIEW
        trade.note = reason
        self._transition(trade, "management", STATE_REVIEW, reason)
        self._save(trade)
        self._notify(trade.trade_id, "review",
                     f"[REVIEW] Automatic management stopped for trade "
                     f"{trade.trade_id}: {reason}. The broker-side stop and target "
                     "are still in place.")
        return {"stopped": True, "state": STATE_REVIEW, "trade_id": trade.trade_id,
                "reason": reason}

    def _finish(self, trade: ManagedTrade, *, reason: str,
                close: dict | None = None) -> dict:
        trade.state = STATE_CLOSED
        trade.management_stopped = True
        if close:
            reason = (f"{reason} Close price {close['price']:g} "
                      f"via the attached {close['kind']}.")
        trade.note = reason
        self._transition(trade, "close", STATE_CLOSED, reason,
                         payload={"close": close} if close else None)
        self._save(trade)
        self._notify(trade.trade_id, "closed",
                     f"[CLOSED] {trade.side.upper()} {trade.symbol} is closed: {reason}.")
        return {"closed": True, "state": STATE_CLOSED, "trade_id": trade.trade_id,
                "reason": reason, "close": close}

    # -- reconciliation ----------------------------------------------------

    def reconcile(self) -> dict:
        """Bring every unfinished trade back into agreement with the broker.

        Only trades this project owns are touched: the correlation tag is the
        ownership test, so a manual position in the same account is never
        managed.
        """
        summary = {"considered": 0, "open": 0, "closed": 0, "review": 0, "unknown": 0}
        for row in self.ledger.list_trades(states=ACTIVE_STATES):
            trade = ManagedTrade.from_row(row)
            if trade is None:
                continue
            summary["considered"] += 1
            try:
                outcome = self.reconcile_trade(trade)
            except Exception as exc:
                summary["unknown"] += 1
                self.log(f"reconciliation error for {trade.trade_id}: "
                         f"{type(exc).__name__}: {exc}")
                continue
            if outcome.get("state") == STATE_REVIEW:
                summary["review"] += 1
            elif outcome.get("state") == STATE_CLOSED:
                summary["closed"] += 1
            elif outcome.get("state") in {STATE_OPEN, STATE_PARTIAL}:
                summary["open"] += 1
            else:
                summary["unknown"] += 1
        # Trades already flagged for a human are not reconciled — reconciling
        # them would resume management, which is exactly what the flag forbids.
        # They are counted so a restart reports them instead of passing over
        # them in silence.
        summary["awaiting_review"] = len(self.ledger.list_trades(states=(STATE_REVIEW,)))
        # The other direction of divergence: a position the broker still holds
        # for a trade the ledger has already finished. Reconciliation above
        # cannot find it, because it only walks trades that are still active.
        orphans = self.orphaned_positions()
        summary["orphaned"] = len(orphans)
        for orphan in orphans:
            self.log(
                f"ORPHANED POSITION: the broker still holds {orphan['qty']:g} lots "
                f"(position {orphan['position_id']}) for trade "
                f"{orphan['trade_id']}, which the ledger records as "
                f"{orphan['state']!r}. Nothing is managing it.")
        return summary

    def orphaned_positions(self) -> list[dict]:
        """Broker positions whose trade the ledger already holds as finished.

        The ledger is the record and the broker is the fact. When they disagree
        in this direction a live position has been abandoned: it is still open,
        still exposed, and nothing is watching its ladder. No correct sequence
        of transitions produces that state, so it is reported rather than
        repaired - deciding which side is right is a human's job, and a repair
        that guessed would be worse than the alarm.
        """
        try:
            positions = self.broker.positions()
        except BrokerError as exc:
            self.log(f"could not read the broker's positions: {exc}")
            return []
        finished = {STATE_CLOSED, STATE_NOT_COPIED, STATE_BLOCKED,
                    STATE_REJECTED, STATE_REVIEW}
        rows = self.ledger.list_trades(states=tuple(finished))
        by_id = {row["trade_id"]: row for row in rows}
        orphans = []
        for position in positions:
            trade_id = getattr(position, "strategy_id", None)
            row = by_id.get(trade_id)
            if row is None:
                continue
            orphans.append({
                "trade_id": trade_id,
                "position_id": position.id,
                "qty": float(position.qty),
                "state": row["state"],
            })
        return orphans

    def reconcile_trade(self, trade: ManagedTrade) -> dict:
        """Reconcile one trade against the broker's orders and positions."""
        position = self._position_for(trade.trade_id)
        order = self._existing_order(trade.trade_id, allow_cache=False)

        if position is POSITIONS_UNREADABLE:
            # Reconciliation is the last place a live trade could be written
            # off by a failed read. Leave it exactly as it is.
            return {"state": trade.state, "trade_id": trade.trade_id,
                    "unreadable": True}

        if position is None:
            if order is ORDERS_UNREADABLE:
                # An unreadable order feed cannot answer "was this order ever
                # placed", so the trade must not be concluded to be
                # unsubmitted - that conclusion is what lets it be sent again.
                return {"state": trade.state, "trade_id": trade.trade_id,
                        "unreadable": True}
            if order is not None and order.is_filled:
                trade.broker_order_id = order.id
                trade.broker_position_id = order.position_id
                trade.fill_price = float(order.avg_price) or trade.entry
                trade.state = STATE_CLOSED
                trade.management_stopped = True
                trade.note = "the position closed while this process was not running"
                self._transition(trade, "reconcile", STATE_CLOSED, trade.note,
                                 payload={"order_id": order.id,
                                          "avg_price": order.avg_price})
                self._save(trade)
                self._notify(trade.trade_id, "closed",
                             f"[CLOSED] {trade.side.upper()} {trade.symbol} was "
                             f"closed at the broker while this process was not "
                             f"running (average {trade.fill_price:g}).")
                return {"state": STATE_CLOSED, "trade_id": trade.trade_id}
            if order is None:
                # Nothing at the broker and nothing here: the order was never
                # accepted. It may be submitted once.
                trade.state = STATE_VALIDATED
                self._transition(trade, "reconcile", "not_found",
                                 "no order and no position at the broker")
                self._save(trade)
                return {"state": STATE_VALIDATED, "trade_id": trade.trade_id}
            # An order exists but is not filled and no position is open.
            trade.broker_order_id = order.id
            trade.state = STATE_ACCEPTED
            self._transition(trade, "reconcile", STATE_ACCEPTED,
                             f"order {order.id} is at the broker with status "
                             f"{order.status!r} and no position is open")
            self._save(trade)
            return {"state": STATE_ACCEPTED, "trade_id": trade.trade_id}

        trade.broker_position_id = position.id
        average = float(position.avg_price or 0.0)
        trade.fill_price = (average if average > 0
                            else float(trade.fill_price or trade.entry))

        # The ladder must still describe the position. If the broker's
        # attached target is not the final target of the plan, the ordering
        # cannot be established and automatic management stops.
        levels = self._attached_levels(position)
        expected_stop = trade.current_stop or trade.stop
        problems: list[str] = []
        if not levels.known:
            # Nothing about the attached levels can be confirmed, so the
            # ordering of the ladder cannot be established either. The broker
            # still holds the stop and the target; only our management stops.
            problems.append("the broker's open orders could not be read, so the "
                            "attached stop and target cannot be confirmed")
        elif levels.take_profit is None:
            problems.append("the position carries no take profit at the broker")
        elif abs(levels.take_profit - trade.plan.final_target) > 1e-6:
            problems.append(
                f"the broker's target {levels.take_profit:g} is not the plan's "
                f"final target {trade.plan.final_target:g}")
        if levels.known and levels.stop is None:
            problems.append("the position carries no stop loss at the broker")
        elif levels.known and abs(levels.stop - expected_stop) > 1e-6:
            problems.append(
                f"the broker's stop {levels.stop:g} is not the expected stop "
                f"{expected_stop:g}")
        if abs(position.qty - trade.plan.total_size) > 1e-6 and trade.legs_done == 0:
            problems.append(
                f"the position holds {position.qty:g} lots but the plan was "
                f"built for {trade.plan.total_size:g}")

        if problems:
            return self._stop_management(
                trade,
                "the position cannot be reconciled automatically: "
                + "; ".join(problems))

        trade.state = STATE_PARTIAL if trade.legs_done else STATE_OPEN
        self._transition(trade, "reconcile", trade.state,
                         f"the position {position.id} matches the plan",
                         payload={"qty": position.qty, "stop": levels.stop,
                                  "take_profit": levels.take_profit})
        self._save(trade)
        return {"state": trade.state, "trade_id": trade.trade_id}


@dataclass(frozen=True)
class _AttachedLevels:
    stop: float | None
    take_profit: float | None
    #: False when the broker could not be read at all. A level of ``None``
    #: then means "unknown", not "absent", and nothing may act on it.
    known: bool = True
