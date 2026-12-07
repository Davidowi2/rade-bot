"""Show, by running the real code, where the stop move lands and why.

Read-only. It imports the production functions and calls them with the numbers
from the live trade RADE-17b4ea5b (2026-12-07 08:14 UTC). Nothing is written,
no broker is contacted, no order is placed.

    python scripts/prove_breakeven_refusal.py

The trade, from the broker and the ledger:

    published sell 3790, stop 3800, targets 3786 / 3780 / 3770
    filled 3784.83          -> already past TP1 3786
    TP1 leg fired 08:14:21  -> asked for a stop at 3784.83, market was 3784.92
    refused                 -> the stop stayed at 3800
    closed by hand 08:21:46 at 3791.59 for -$13.66
    price then fell to 3771.73 by 09:54

The move could not succeed: for a short, a stop must sit *above* the market,
and breakeven 3784.83 was below it. That is arithmetic, not a race.

Four things are shown:

1. the plan the engine builds now, and where its stop move sits;
2. TP1 - no leg, so nothing is attempted and nothing is claimed;
3. TP2 - the move asks for breakeven with room to spare, and is accepted;
4. why an accepted trade always has that room.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rade.execution.ladder import (  # noqa: E402
    _hold_to_final_plan,
    stop_move_is_risk_reducing,
)

SIDE = "sell"
PUBLISHED_ENTRY = 3790.0
STOP = 3800.0
TP1, TP2, TP3 = 3786.0, 3780.0, 3770.0
FILL = 3784.83
MARKET_AT_TP1 = 3784.92      # the ask when the old leg fired
MARKET_AT_TP2 = 3780.10      # the ask when TP2 prints
SIZE = 0.02
UNITS = 100.0


def rule(title: str) -> None:
    print()
    print(title)
    print("-" * len(title))


def dollars(level: float) -> str:
    return f"${abs(level - FILL) * UNITS * SIZE:.2f}"


def main() -> int:
    plan = _hold_to_final_plan(
        side=SIDE, entry=PUBLISHED_ENTRY, stop=STOP,
        used=[TP1, TP2, TP3], ignored=(), size=SIZE,
        lot_step=0.01, min_lot=0.01)

    rule("1. the plan the engine builds now")
    print(f"policy          : {plan.policy}")
    for leg in plan.legs:
        print(f"  {leg.label:4s} action={leg.action:14s} "
              f"target={leg.target:g}  stop_after={leg.stop_after_kind}")
    print()
    # R is measured from the published entry to the published stop, which is
    # how the channel quotes its levels. On this call 1R is 10 points, so TP2
    # at 3780 sits 1.0R in - not the 1.40R the median call has.
    r_in = (PUBLISHED_ENTRY - TP2) / (STOP - PUBLISHED_ENTRY)
    print("TP1 has no leg: it is held through in full. The stop move sits at")
    print(f"TP2 {TP2:g}, which is {r_in:.2f}R in "
          f"({PUBLISHED_ENTRY - TP2:g} points from the entry, "
          f"1R being {STOP - PUBLISHED_ENTRY:g}).")

    rule("2. at TP1 - nothing is attempted")
    at_tp1 = [leg for leg in plan.legs if leg.target == TP1]
    print(f"legs targeting TP1 {TP1:g} : {len(at_tp1)}")
    print()
    print("The old plan had one, and it asked for this level:")
    ok_old, why_old = stop_move_is_risk_reducing(
        side=SIDE, old_stop=STOP, new_stop=FILL, price=MARKET_AT_TP1)
    print(f"  stop {FILL:g} against market {MARKET_AT_TP1:g} -> accepted={ok_old}")
    print(f"  {why_old}")
    print()
    print("That is the line the deployed log carried at 08:14:21. It is why the")
    print(f"stop stayed at {STOP:g}, and why an operator was told something had")
    print("gone wrong when nothing had.")

    rule("3. at TP2 - the move is accepted")
    leg = plan.legs[0]
    level = leg.stop_after(fill_price=FILL)
    ok_new, why_new = stop_move_is_risk_reducing(
        side=SIDE, old_stop=STOP, new_stop=level, price=MARKET_AT_TP2)
    print(f"the leg asks for: {level:g}   (our fill, i.e. breakeven)")
    print(f"market at TP2   : {MARKET_AT_TP2:g}")
    print(f"room            : {level - MARKET_AT_TP2:.2f} points")
    print(f"accepted        : {ok_new}")
    print(f"reason          : {why_new}")
    print()
    print(f"The stop then sits {abs(level - FILL):.2f} points from our fill, so the")
    print("trade stops being a loss at that level, and the risk carried through")
    print(f"TP1 was {dollars(STOP)} - what the trade was sized for.")

    rule("4. why TP2 has that room")
    print("The entry floor refuses any fill with r < 0.9, where")
    print("    r = (final - price) / (price - stop)")
    print("For this call, r = 0.9 is exactly a fill of 3784.21. TP2 is 3780, so")
    print("an accepted trade is filled at least 4.21 points on the safe side of")
    print("TP2 - and therefore has room for the stop there.")
    print()
    print("That is not universal. A fill at TP2 has r = (final - TP2)/(TP2 + 1R):")
    print("0.50 on this call, 0.35 on the channel's median call, both under the")
    print("floor. It stops holding once TP2 sits within about 0.6R of the entry.")
    print("Below that a fill can land past TP2 and the move is refused - and the")
    print("stop then stays at the trade's own 1R, which is what it was sized for.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
