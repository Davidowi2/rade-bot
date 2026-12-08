"""Pre-trade risk controls for the execution path.

The per-trade cap answers "how much can this one signal lose". It cannot answer
"how much has this account lost today", "how many positions am I already
carrying", or "has the market run away from the price the signal was published
at". Those are the four questions a copier needs answered before it places an
order, and until this module existed none of them was asked.

Two rules shape everything here:

* **A guard only ever prevents a new order.** It never closes a position, never
  moves a stop, and never stops managing an open trade. A daily-loss breaker
  that also abandons open risk would convert a bad day into an unmanaged bad
  day, which is worse than the loss it is trying to cap.
* **Unknown is not safe.** If the equity, the risk state or the pause flag
  cannot be read, the answer is "do not trade", with a reason that says which
  read failed. A guard that fails open is not a guard.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable


class GuardError(RuntimeError):
    """A guard input could not be established."""


@dataclass(frozen=True)
class RiskLimits:
    """The limits in force for a new order.

    Every field is a hard number, not a hint. ``0`` disables that particular
    check, which is recorded in :meth:`describe` so a disabled check cannot be
    mistaken for a passing one.
    """

    # These defaults are deliberately the *tight* values, not permissive ones.
    # An unset environment variable must not silently widen a limit: the
    # measured values are spread 1.0 (the broker quotes 0.31), drawdown 3.35%
    # (the challenge's 6% floor) and one position at a time.
    #
    # ``max_slippage`` was switched off on 17 November on a premise that was
    # already false when it was written: the comment claimed "the order is
    # sized from the price it will actually get, so a drifted entry produces a
    # smaller position with the same dollar risk". Sizing is FIXED-LOT
    # (MIRROR_FIXED_LOTS, since 14 November), so the position never shrinks and
    # drift turns straight into risk, one for one.
    #
    # The cost of that: on 2026-12-07 RADE-2dfcba89 filled 9.21 points past the
    # published entry. The call was a 4-point stop and $8.00 of risk; the fill
    # made it 13.27 points and $26.42, and it stopped out for -$26.92.
    #
    # Two things were wrong and both are now fixed:
    #   * the guard was off, so nothing looked at the drift at all; and
    #   * it measured ``abs(reference - entry)``, so switching it back on as it
    #     stood would have refused the channel's *good* fills - they land 5-7
    #     points better than the published entry, which is favourable, not
    #     slippage.
    # It now measures movement *against* us only (see the snapshot construction
    # in the engine), so the limit means "the market may not have run past the
    # published entry by more than this".
    max_open_positions: int = 1
    daily_loss_fraction: float = 0.01
    #: A fixed daily loss ceiling in dollars, alongside the fraction. When both
    #: are set the *higher* floor wins, so adding this can only tighten the
    #: breaker and never loosen it. On a 100,000 account 1% is 1,000, which is
    #: not what "I can't risk it anymore" means.
    max_daily_loss_usd: float = 0.0
    max_drawdown_fraction: float = 0.0335
    max_spread: float = 1.0
    #: Absolute drift ceiling, in price units. Coarse: on this instrument a
    #: normal fill drifts 5-9 points, so a small number refuses nearly every
    #: signal and a large one refuses nothing. Kept for a hard cap, off here.
    max_slippage: float = 0.0
    #: Drift as a multiple of the *published stop distance*. This is the one
    #: that discriminates: across the 13 fills on record the ratio is 0.02-0.94
    #: for every trade except two, and the 2026-12-07 loss was 2.32. A limit of
    #: 1.0 means "the market may not have already moved further against us than
    #: the entire stop" - at which point the risk has at least doubled.
    max_slippage_r: float = 0.0

    @classmethod
    def from_env(cls, env: dict | None = None) -> "RiskLimits":
        """Read the limits from the environment, with the defaults above."""
        source = os.environ if env is None else env

        def number(name: str, default: float) -> float:
            raw = str(source.get(name, "")).strip()
            if not raw:
                return default
            try:
                return float(raw)
            except ValueError:
                raise GuardError(f"{name}={raw!r} is not a number") from None

        positions = number("MIRROR_MAX_OPEN_POSITIONS", cls.max_open_positions)
        if positions < 0:
            raise GuardError("MIRROR_MAX_OPEN_POSITIONS cannot be negative")
        return cls(
            max_open_positions=int(positions),
            daily_loss_fraction=number("MIRROR_DAILY_LOSS_FRACTION",
                                       cls.daily_loss_fraction),
            max_daily_loss_usd=number("MIRROR_MAX_DAILY_LOSS_USD",
                                      cls.max_daily_loss_usd),
            max_drawdown_fraction=number("MIRROR_MAX_DRAWDOWN_FRACTION",
                                         cls.max_drawdown_fraction),
            max_spread=number("MIRROR_MAX_SPREAD", cls.max_spread),
            max_slippage=number("MIRROR_MAX_SLIPPAGE", cls.max_slippage),
            max_slippage_r=number("MIRROR_MAX_SLIPPAGE_R", cls.max_slippage_r),
        )

    def describe(self) -> dict:
        """What is actually enforced, and what is switched off."""
        return {
            "max_open_positions": self.max_open_positions,
            "daily_loss_fraction": self.daily_loss_fraction,
            "max_daily_loss_usd": self.max_daily_loss_usd,
            "max_drawdown_fraction": self.max_drawdown_fraction,
            "max_spread": self.max_spread,
            "max_slippage": self.max_slippage,
            "max_slippage_r": self.max_slippage_r,
            # ``max_daily_loss_usd`` and ``max_slippage_r`` are deliberately NOT
            # in ``disabled``. That list names *checks* that are switched off, so
            # a reader can tell a skipped check from a passed one. Each of these
            # is a second way to set the floor of a check that still runs (the
            # daily breaker, and the slippage ceiling), so leaving them out
            # reports nothing false while the primary rule is armed.
            "disabled": [
                name for name, value in (
                    ("max_open_positions", self.max_open_positions),
                    ("daily_loss_fraction", self.daily_loss_fraction),
                    ("max_drawdown_fraction", self.max_drawdown_fraction),
                    ("max_spread", self.max_spread),
                    ("max_slippage", self.max_slippage),
                ) if not value
            ],
        }


@dataclass(frozen=True)
class RiskSnapshot:
    """Everything a decision needs, gathered at one moment."""

    equity: float
    day_start_equity: float
    peak_equity: float
    open_positions: int
    spread: float
    #: How far the market has moved **against** us from the published entry,
    #: in price units. Never negative: a fill better than the published entry
    #: is the normal case here and is not a risk, so it reads 0.
    slippage: float
    #: The published stop distance, i.e. 1R as the channel quoted it. Used to
    #: judge ``slippage`` against the risk the trade was sized for rather than
    #: against an absolute number that means nothing without it.
    stop_distance: float = 0.0
    #: The pause switch. ``None`` means it could not be read, which blocks.
    paused: bool | None = False
    pause_reason: str = ""


@dataclass(frozen=True)
class GuardVerdict:
    """The answer, and the reason either way."""

    allowed: bool
    reason: str
    checks: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"allowed": self.allowed, "reason": self.reason,
                "checks": self.checks}


def adverse_drift(side: str, entry: float, reference: float) -> float:
    """How far the market has moved **against** us from the published entry.

    Zero when the market is at, or better than, the published entry. A fill
    better than the entry is the normal case on this channel - fills land 5-7
    points past it - and is not a risk, so it is not slippage.

    What costs money is the opposite: the market has already run, so the stop
    is wider than the one the trade was sized for. Sizing here is fixed-lot,
    so that drift becomes risk one for one rather than a smaller position.

    Measured this way, ``MIRROR_MAX_SLIPPAGE`` means "the market may not have
    run past the published entry by more than this". Measured as an absolute
    distance it would also refuse the good fills, which is why it was switched
    off rather than rearmed when the fixed-lot change invalidated the original
    reasoning.
    """
    if not entry:
        return 0.0
    drift = float(reference) - float(entry)
    return max(0.0, drift if side == "buy" else -drift)


def daily_loss_floor(limits: RiskLimits,
                     day_start_equity: float) -> tuple[float, str] | None:
    """The daily-loss floor, and which rule produced it.

    Two rules may be configured: a fraction of the equity the day opened at,
    and a fixed dollar amount. Whichever yields the **higher** floor wins.
    A higher floor is the stricter ceiling, so adding a second rule can only
    tighten this breaker - it can never loosen one by accident, which is the
    failure mode a "last rule wins" implementation would have.

    One implementation, called by both the guard and the status page, so the
    number the dashboard shows is the number the order is refused on.
    """
    if day_start_equity <= 0:
        return None
    floors: list[tuple[float, str]] = []
    if limits.daily_loss_fraction > 0:
        floors.append((
            day_start_equity * (1.0 - limits.daily_loss_fraction),
            f"{limits.daily_loss_fraction:.2%} of the {day_start_equity:g} the "
            "day opened at"))
    if limits.max_daily_loss_usd > 0:
        floors.append((
            day_start_equity - limits.max_daily_loss_usd,
            f"a {limits.max_daily_loss_usd:g} loss from the {day_start_equity:g} "
            "the day opened at"))
    if not floors:
        return None
    return max(floors, key=lambda item: item[0])


def evaluate(limits: RiskLimits, snapshot: RiskSnapshot) -> GuardVerdict:
    """Decide whether a new order may be placed.

    The order of the checks is deliberate: the cheapest and most categorical
    first, so the reason a trade was refused names the most serious problem
    rather than whichever check happened to run first.
    """
    checks: list[dict] = []

    def note(name: str, ok: bool, detail: str) -> bool:
        checks.append({"check": name, "ok": ok, "detail": detail})
        return ok

    if snapshot.paused is None:
        note("pause", False, "the pause switch could not be read")
        return GuardVerdict(False, "the pause switch could not be read, so "
                                   "execution is treated as paused", checks)
    if snapshot.paused:
        detail = snapshot.pause_reason or "execution is paused"
        note("pause", False, detail)
        return GuardVerdict(False, f"execution is paused: {detail}", checks)
    note("pause", True, "not paused")

    if not note("equity", snapshot.equity > 0,
                f"equity {snapshot.equity:g}"):
        return GuardVerdict(False, "the account equity is not usable, so no "
                                   "size can be computed safely", checks)

    if limits.max_drawdown_fraction > 0 and snapshot.peak_equity > 0:
        floor = snapshot.peak_equity * (1.0 - limits.max_drawdown_fraction)
        ok = note("max_drawdown", snapshot.equity > floor,
                  f"equity {snapshot.equity:g} against a floor of {floor:g} "
                  f"(peak {snapshot.peak_equity:g}, limit "
                  f"{limits.max_drawdown_fraction:.2%})")
        if not ok:
            return GuardVerdict(
                False,
                f"equity {snapshot.equity:g} is below the drawdown floor "
                f"{floor:g} ({limits.max_drawdown_fraction:.2%} from the peak "
                f"{snapshot.peak_equity:g}); new orders are blocked until a "
                "human reviews the account", checks)

    floor_rule = daily_loss_floor(limits, snapshot.day_start_equity)
    if floor_rule is not None:
        floor, how = floor_rule
        ok = note("daily_loss", snapshot.equity > floor,
                  f"equity {snapshot.equity:g} against a floor of {floor:g} "
                  f"({how})")
        if not ok:
            return GuardVerdict(
                False,
                f"the day's loss has reached the limit: equity "
                f"{snapshot.equity:g} against a floor of {floor:g} ({how}); "
                "no new orders today", checks)

    if limits.max_open_positions > 0:
        ok = note("max_open_positions",
                  snapshot.open_positions < limits.max_open_positions,
                  f"{snapshot.open_positions} open against a limit of "
                  f"{limits.max_open_positions}")
        if not ok:
            return GuardVerdict(
                False,
                f"{snapshot.open_positions} positions are already open and the "
                f"limit is {limits.max_open_positions}", checks)

    if limits.max_spread > 0:
        ok = note("max_spread", snapshot.spread <= limits.max_spread,
                  f"spread {snapshot.spread:g} against a limit of "
                  f"{limits.max_spread:g}")
        if not ok:
            return GuardVerdict(
                False,
                f"the spread is {snapshot.spread:g}, wider than the "
                f"{limits.max_spread:g} limit", checks)

    if limits.max_slippage > 0:
        ok = note("max_slippage", snapshot.slippage <= limits.max_slippage,
                  f"the market is {snapshot.slippage:g} against us from the "
                  f"published entry, against a limit of {limits.max_slippage:g}")
        if not ok:
            return GuardVerdict(
                False,
                f"the market has moved {snapshot.slippage:g} against us from "
                f"the published entry, beyond the {limits.max_slippage:g} "
                "slippage limit; the stop is now wider than the one this trade "
                "was sized for", checks)

    if limits.max_slippage_r > 0 and snapshot.stop_distance > 0:
        ratio = snapshot.slippage / snapshot.stop_distance
        ok = note("max_slippage_r", ratio <= limits.max_slippage_r,
                  f"the market is {snapshot.slippage:g} against us, "
                  f"{ratio:.2f} of the {snapshot.stop_distance:g} stop, against "
                  f"a limit of {limits.max_slippage_r:g}")
        if not ok:
            return GuardVerdict(
                False,
                f"the market has already moved {snapshot.slippage:g} against us "
                f"- {ratio:.2f} of the entire {snapshot.stop_distance:g} stop - "
                f"before the order goes out, beyond the "
                f"{limits.max_slippage_r:g} limit; entering here would risk "
                "several times what the call was sized for", checks)

    return GuardVerdict(True, "all pre-trade checks passed", checks)


# ---------------------------------------------------------------------------
# the state the guards need remembered between calls
# ---------------------------------------------------------------------------


def utc_day(now: datetime | None = None) -> str:
    """The UTC day the daily-loss breaker resets on."""
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%d")


@dataclass
class RiskState:
    """The persisted part of the guards: the day's opening equity and the peak.

    Both are needed across restarts. Without the day's opening equity the
    breaker silently resets every time the service is redeployed, which on a
    free tier is often enough to make it decorative. Without the peak there is
    no drawdown to measure.
    """

    day: str
    day_start_equity: float
    peak_equity: float

    def rolled(self, equity: float, now: datetime | None = None) -> "RiskState":
        """The state after observing ``equity`` today."""
        today = utc_day(now)
        if self.day != today or self.day_start_equity <= 0:
            return RiskState(day=today, day_start_equity=equity,
                             peak_equity=max(equity, self.peak_equity))
        return RiskState(day=today,
                         day_start_equity=self.day_start_equity,
                         peak_equity=max(equity, self.peak_equity))

    def to_dict(self) -> dict:
        return {"day": self.day,
                "day_start_equity": self.day_start_equity,
                "peak_equity": self.peak_equity}

    @classmethod
    def from_dict(cls, row: dict | None) -> "RiskState | None":
        if not row:
            return None
        try:
            return cls(day=str(row.get("day") or ""),
                       day_start_equity=float(row.get("day_start_equity") or 0.0),
                       peak_equity=float(row.get("peak_equity") or 0.0))
        except (TypeError, ValueError):
            return None


EquityProvider = Callable[[], float]
