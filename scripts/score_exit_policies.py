"""Score every exit policy this project can run, on the calls the shadow saw.

Reads the live store (Supabase when configured, the local SQLite file
otherwise) and scores each resolved call under each policy **at the fill and
the risk that call would actually have had**. Nothing is read from the archived
cohort, and no bars are invented: the only inputs are the channel's own targets,
the entry the copier would have paid, and the stop the channel published.

The point of the script is to make the choice of exit policy re-derivable at any
time instead of being a claim in a docstring.

    python scripts/score_exit_policies.py            # last 30 days
    python scripts/score_exit_policies.py --days 90

What each policy does, in the terms the engine implements:

``hold_to_final``      broker TP at TP3; stop to breakeven at TP1. The policy
                       before 2026-12-09.
``trail_to_target``    broker TP at TP3; stop to breakeven at TP1, then onto
                       TP2 at TP2. The configured policy since 2026-12-09.
``tp_at_tp2``          broker TP at TP2; stop to breakeven at TP1.
``tp_at_tp1``          broker TP at TP1; no stop move.
``lock_tp1_at_tp2``    broker TP at TP3; stop to TP1 at TP2.
``copy_his_exits``     close at each target he announces. Needs a closable
                       leg per target, which 0.02 lots cannot express.

A call that never reached its first target is scored -1R under every policy.
A call that reached a target and is later stopped out is scored at the level
that stop sits on, because that is where the position leaves.
"""
from __future__ import annotations

import argparse
import statistics
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

try:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
except Exception:  # pragma: no cover - dotenv is a convenience, not a need
    pass

from rade.observer.store import make_ledger  # noqa: E402

PIPS_PER_POINT = 10.0


def r_from(fill: float, level: float, side: str, risk: float) -> float:
    """Reward in R from our fill to ``level``. Sign follows the trade."""
    if risk <= 0:
        return 0.0
    return ((level - fill) if side == "buy" else (fill - level)) / risk


def score(leg: int, r: list[float], count: int) -> dict[str, float]:
    """Every policy's return for one call, given how far it got.

    ``leg`` is the highest target the channel announced for that call, so it is
    the only record of the path available: the shadow sees announcements, never
    the ticks between them. A policy is therefore scored on the level it would
    have left at, not on a simulated walk - which is conservative for the
    trailing policies, because a stop parked on a target can only take the
    position out at that target or better.
    """
    final = r[count - 1]
    never = leg == 0
    at = lambda k: r[min(k, count) - 1] if leg >= k else None  # noqa: E731

    out = {}
    # Broker TP at TP3, stop to breakeven at TP1.
    out["hold_to_final"] = -1.0 if never else (final if leg >= count else 0.0)
    # Broker TP at TP3, stop to breakeven at TP1 then onto TP2 at TP2.
    if never:
        out["trail_to_target"] = -1.0
    elif leg >= count:
        out["trail_to_target"] = final
    elif leg >= 2:
        out["trail_to_target"] = at(2)
    else:
        out["trail_to_target"] = 0.0
    # Broker TP at TP2, stop to breakeven at TP1.
    out["tp_at_tp2"] = -1.0 if never else (at(2) if leg >= 2 else 0.0)
    # Broker TP at TP1.
    out["tp_at_tp1"] = -1.0 if never else at(1)
    # Broker TP at TP3, stop to TP1 at TP2.
    if never:
        out["lock_tp1_at_tp2"] = -1.0
    elif leg >= count:
        out["lock_tp1_at_tp2"] = final
    elif leg >= 2:
        out["lock_tp1_at_tp2"] = at(1)
    else:
        out["lock_tp1_at_tp2"] = 0.0
    # Close at each announced target.
    out["copy_his_exits"] = -1.0 if never else at(leg)
    return out


def load(days: int) -> list[dict]:
    ledger = make_ledger()
    until = datetime.now(timezone.utc)
    since = until - timedelta(days=days)
    rows = ledger.shadow_rows(since=since, until=until)
    return [row for row in rows if isinstance(row.get("shadow"), dict)]


def sweep_floor(rows: list[dict], floors=(0.9, 0.8, 0.7, 0.6, 0.5, 0.4, 0.3, 0.2, 0.1, 0.0)) -> None:
    """What each entry floor would have admitted, and what it paid.

    The floor is measured against the reward left to the FINAL target from the
    price the copier would have paid - the same number the engine's gate uses.
    Each admitted call is then scored under ``trail_to_target``, the configured
    policy, so the table is the floor's cost and benefit under the policy that
    actually runs.

    A call the shadow never resolved has no fill and no outcome, so it cannot
    be scored either way; it is excluded and counted, not silently treated as
    a win or a loss.
    """
    scored: list[tuple[float, float]] = []   # (r to final at the fill, trail R)
    unresolved = 0
    for row in rows:
        shadow = row["shadow"]
        targets = [float(t) for t in shadow.get("targets") or []]
        if not targets or not shadow.get("resolved"):
            unresolved += 1
            continue
        side = str(shadow["side"])
        fill = float(shadow["our_fill"])
        risk = float(shadow["risk_points"])
        rs = [r_from(fill, t, side, risk) for t in targets]
        leg = min(int(shadow.get("announced_leg") or 0), len(rs))
        scored.append((rs[-1], score(leg, rs, len(rs))["trail_to_target"]))

    print(f"\nentry floor sweep ({len(scored)} resolved calls, "
          f"{unresolved} unresolved and excluded)")
    header = f"{'floor':>6}{'taken':>7}{'skip':>6}{'mean R':>9}{'med R':>8}{'total R':>9}{'wins':>7}"
    print(header)
    print("-" * len(header))
    for floor in floors:
        taken = [trail for r_final, trail in scored if r_final >= floor]
        if not taken:
            print(f"{floor:>6.1f}{0:>7d}{len(scored):>6d}      (nothing admitted)")
            continue
        print(f"{floor:>6.1f}{len(taken):>7d}{len(scored) - len(taken):>6d}"
              f"{statistics.mean(taken):>+9.3f}{statistics.median(taken):>+8.3f}"
              f"{sum(taken):>+9.2f}"
              f"{sum(1 for v in taken if v > 0.02) / len(taken):>6.0%}")
    print("\nThe floor is a break-even, not a preference: it belongs to the exit "
          "policy, and it has to be re-derived whenever that policy changes.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--sweep", action="store_true",
                        help="also score what each entry floor would have admitted")
    args = parser.parse_args()

    rows = load(args.days)
    if not rows:
        print("no shadow rows in the window; nothing to score")
        return 1

    if args.sweep:
        sweep_floor(rows)
        return 0

    scored: list[dict[str, float]] = []
    drifts: list[float] = []
    for row in rows:
        shadow = row["shadow"]
        drifts.append(float(shadow.get("adverse_drift_points") or 0.0))
        targets = [float(t) for t in shadow.get("targets") or []]
        if not targets or not shadow.get("resolved"):
            scored.append(score(0, [-1.0] * max(1, len(targets)), max(1, len(targets))))
            continue
        side = str(shadow["side"])
        fill = float(shadow["our_fill"])
        risk = float(shadow["risk_points"])
        rs = [r_from(fill, t, side, risk) for t in targets]
        leg = int(shadow.get("announced_leg") or 0)
        scored.append(score(min(leg, len(rs)), rs, len(rs)))

    names = list(scored[0].keys())
    print(f"{len(scored)} calls over the last {args.days} days")
    print(f"mean adverse drift at the fill: "
          f"{statistics.mean(drifts):.2f} points "
          f"(median {statistics.median(drifts):.2f})\n")
    header = f"{'policy':<20}{'mean R':>9}{'median R':>10}{'wins':>8}{'losses':>8}"
    print(header)
    print("-" * len(header))
    ranked = []
    for name in names:
        values = [row[name] for row in scored]
        mean = statistics.mean(values)
        median = statistics.median(values)
        wins = sum(1 for v in values if v > 0.02) / len(values)
        losses = sum(1 for v in values if v < -0.02) / len(values)
        ranked.append((mean, name, median, wins, losses))
    for mean, name, median, wins, losses in sorted(ranked, reverse=True):
        print(f"{name:<20}{mean:>+9.3f}{median:>+10.3f}"
              f"{wins:>7.0%}{losses:>8.0%}")
    print("\nR is measured from the price the copier would have paid, against "
          "the distance from that price to the channel's stop.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
