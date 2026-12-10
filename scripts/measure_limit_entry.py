"""Would waiting for his price beat chasing the market to it?

The copier fills at whatever the market is when the message reaches it, and on
every resolved call so far that was *worse* than the entry the channel
published. This script measures the alternative that was never tested: place a
limit order at his published entry, and if price never comes back, do not trade.

For each call the shadow observer resolved it fetches the broker's own 1-minute
bars from the minute the message was posted, then answers two questions:

1. Did price ever trade back to his entry inside the horizon? If it did not,
   the limit order never fills and the call is simply not copied.
2. If it did fill, what did the trade pay from *his* price, under the exit
   policy the bot actually runs?

The comparison is deliberately like-for-like: the same calls, the same exits,
the same risk arithmetic. The only thing that changes is the price.

    python scripts/measure_limit_entry.py                # 30 days, 4h horizon
    python scripts/measure_limit_entry.py --hours 8

Bars come from the broker at run time. Nothing here reads the archived cohort.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

try:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
except Exception:  # pragma: no cover
    pass

from rade.execution.gateway import tradelocker_gateway_from_env  # noqa: E402
from rade.observer.store import make_ledger  # noqa: E402
from measure_exit_strategies import _bars  # noqa: E402
from score_exit_policies import r_from, score  # noqa: E402


def walk(side: str, bars, stop: float, targets: list[float]) -> tuple[int, bool]:
    """Highest target reached before the stop, and whether the stop was hit.

    Conservative in both directions that matter: the stop is tested before the
    targets inside each bar, so a bar that touches both counts as a loss, and a
    position still open at the end of the horizon is reported as open rather
    than credited with a target it might never have reached.
    """
    leg = 0
    for _t, _o, hi, lo, _c in bars:
        if side == "sell":
            if hi >= stop:
                return leg, True
            while leg < len(targets) and lo <= targets[leg]:
                leg += 1
        else:
            if lo <= stop:
                return leg, True
            while leg < len(targets) and hi >= targets[leg]:
                leg += 1
    return leg, False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--hours", type=int, default=4)
    args = parser.parse_args()

    ledger = make_ledger()
    until = datetime.now(timezone.utc)
    rows = ledger.shadow_rows(since=until - timedelta(days=args.days), until=until)
    rows = [r for r in rows if isinstance(r.get("shadow"), dict)]
    rows = [r["shadow"] for r in rows if r["shadow"].get("resolved")
            and r["shadow"].get("targets")]
    if not rows:
        print("no resolved shadow rows in the window")
        return 1

    gateway = tradelocker_gateway_from_env()

    limit_r: list[float] = []
    chase_r: list[float] = []
    filled = skipped = open_at_end = unreadable = 0
    retrace_needed: list[float] = []
    retrace_got: list[float] = []

    for shadow in rows:
        targets = [float(t) for t in shadow["targets"]]
        side = str(shadow["side"])
        entry = float(shadow["published_entry"])
        stop = float(shadow["stop"])
        our_fill = float(shadow["our_fill"])
        t0 = datetime.fromisoformat(shadow["posted_at"].replace("Z", "+00:00"))

        # What chasing paid, from the fill we actually got.
        risk_fill = abs(our_fill - stop)
        rs_fill = [r_from(our_fill, t, side, risk_fill) for t in targets]
        leg = min(int(shadow.get("announced_leg") or 0), len(rs_fill))
        chase_r.append(score(leg, rs_fill, len(rs_fill))["trail_to_target"])

        try:
            bars = _bars(gateway, t0, t0 + timedelta(hours=args.hours))
        except Exception:
            unreadable += 1
            continue
        if not bars:
            unreadable += 1
            continue

        # How far price had to come back for his price to be available at all.
        need = (entry - our_fill) if side == "sell" else (our_fill - entry)
        retrace_needed.append(max(0.0, need))

        # Did price return to his entry, and on which bar?
        fill_at = None
        for i, (_t, _o, hi, lo, _c) in enumerate(bars):
            if (side == "sell" and hi >= entry) or (side == "buy" and lo <= entry):
                fill_at = i
                break
        if fill_at is None:
            skipped += 1
            continue

        filled += 1
        after = bars[fill_at:]
        leg2, stopped = walk(side, after, stop, targets)
        if leg2 == 0 and not stopped:
            open_at_end += 1
            limit_r.append(0.0)
            continue
        risk = abs(entry - stop)
        rs = [r_from(entry, t, side, risk) for t in targets]
        limit_r.append(score(leg2, rs, len(rs))["trail_to_target"])

    def show(name: str, values: list[float]) -> None:
        if not values:
            print(f"{name:<34} no data")
            return
        print(f"{name:<34} mean {statistics.mean(values):+7.3f}  "
              f"median {statistics.median(values):+7.3f}  n {len(values)}")

    print(f"{len(rows)} resolved calls, {args.hours}h horizon, 1-minute bars\n")
    print(f"limit at his entry filled : {filled}  "
          f"({filled / max(1, len(rows)):.0%})")
    print(f"never came back, skipped  : {skipped}  "
          f"({skipped / max(1, len(rows)):.0%})")
    print(f"still open at horizon     : {open_at_end}")
    print(f"bars unreadable           : {unreadable}")
    if retrace_needed:
        print(f"retrace needed to fill    : median {statistics.median(retrace_needed):.2f} pts")
    print()
    show("chase (what we do now)", chase_r)
    show("limit at his entry", limit_r)
    print()
    print("The limit column counts a skipped call as absent, not as zero: the "
          "question is what a trade taken at his price pays, not what the "
          "skips cost.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
