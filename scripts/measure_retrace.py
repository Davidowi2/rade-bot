"""Measure, on real 1-minute paths, how often a call that reaches TP1 also
reaches TP3 — under each candidate stop.

This is the number the exit decision turns on. The channel's announcements say
a target was reached; they cannot say whether the price dipped back to TP1 on
the way, and that dip is what closes a trade whose stop sits at TP1.

Bars come from ``fetch_bars.py`` (fetched from the broker). No stored replay
input and no archived cohort is read.

Three policies, simulated on the same paths:

    tp1_stop   stop moves to TP1 once TP1 is touched   (what runs today)
    be_stop    stop moves to the entry once TP1 is touched
    exit_tp1   close the whole position at TP1

and one that is derived from the ``be_stop`` path rather than walked again:

    split_be   close half at TP1, run the other half on a breakeven stop

Within a bar the pessimistic order is used: if a bar both dips to the stop and
touches a target, the stop is taken to have fired first. 1-minute bars are the
finest resolution available, so this is the honest bound.

    python scripts/measure_retrace.py
    python scripts/measure_retrace.py --since 2026-06-01
"""
from __future__ import annotations

import argparse
import bisect
import csv
import gzip
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rade.observer.mirror_pipeline import (  # noqa: E402
    PIPS_PER_POINT,
    parse_message_signal,
)

MAX_HOLD = timedelta(days=7)
DUPLICATE_WINDOW = timedelta(hours=6)


def load_bars(path: Path) -> tuple[list[int], list[tuple[float, float, float, float]]]:
    stamps: list[int] = []
    bars: list[tuple[float, float, float, float]] = []
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            try:
                stamps.append(int(row["t"]))
                bars.append((float(row["o"]), float(row["h"]),
                             float(row["l"]), float(row["c"])))
            except (KeyError, TypeError, ValueError):
                continue
    order = sorted(range(len(stamps)), key=lambda i: stamps[i])
    return [stamps[i] for i in order], [bars[i] for i in order]


def _walk(bars, stamps, start_index: int, side: str, stop: float,
          tp1: float, tp3: float, *, after_tp1_stop: float | None) -> dict:
    """Walk forward from ``start_index`` and report what the path did.

    ``after_tp1_stop`` is the stop used once TP1 has been touched. When it is
    ``None`` the position is closed at TP1 instead.
    """
    long = side == "buy"
    limit = stamps[start_index] + int(MAX_HOLD.total_seconds() * 1000)
    reached_tp1 = False
    touched_index = None

    for index in range(start_index, len(stamps)):
        if stamps[index] > limit:
            break
        _, high, low, _ = bars[index]

        if not reached_tp1:
            hit_stop = low <= stop if long else high >= stop
            hit_tp1 = high >= tp1 if long else low <= tp1
            if hit_stop:
                return {"outcome": "stop_before_tp1", "tp1": False, "tp3": False}
            if hit_tp1:
                reached_tp1 = True
                touched_index = index
                if after_tp1_stop is None:
                    return {"outcome": "exit_at_tp1", "tp1": True, "tp3": False}
                if after_tp1_stop == tp1:
                    # The stop is now the level just touched; it cannot fire on
                    # the bar that touched it, or every trade would end there.
                    continue
            continue

        # After TP1: the stop is live from the next bar onward.
        if index == touched_index:
            continue
        hit_stop = low <= after_tp1_stop if long else high >= after_tp1_stop
        hit_tp3 = high >= tp3 if long else low <= tp3
        if hit_stop:
            return {"outcome": "stopped_after_tp1", "tp1": True, "tp3": False}
        if hit_tp3:
            return {"outcome": "reached_tp3", "tp1": True, "tp3": True}

    if reached_tp1:
        return {"outcome": "open_at_horizon", "tp1": True, "tp3": False}
    return {"outcome": "never_reached_tp1", "tp1": False, "tp3": False}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--messages", default=str(ROOT / "data" / "fetched" / "channel_2026-12-03.jsonl"))
    parser.add_argument("--bars", default=str(ROOT / "data" / "fetched" / "bars_1m.csv.gz"))
    parser.add_argument("--since", default=None)
    args = parser.parse_args()

    stamps, bars = load_bars(Path(args.bars))
    if not stamps:
        print("no bars: run scripts/fetch_bars.py first", file=sys.stderr)
        return 2
    print(f"bars {len(stamps)}  {datetime.fromtimestamp(stamps[0]/1000, timezone.utc):%Y-%m-%d}"
          f" → {datetime.fromtimestamp(stamps[-1]/1000, timezone.utc):%Y-%m-%d}")

    rows = [json.loads(line) for line in open(args.messages, encoding="utf-8")]
    rows.sort(key=lambda row: row["id"])
    cutoff = None
    if args.since:
        cutoff = datetime.fromisoformat(args.since)
        if cutoff.tzinfo is None:
            cutoff = cutoff.replace(tzinfo=timezone.utc)

    seen: dict[tuple, datetime] = {}
    calls: list[dict] = []
    for row in rows:
        parsed = parse_message_signal(row["text"])
        if not parsed or str(parsed["entry_type"]) != "market":
            continue
        when = datetime.fromisoformat(row["date"])
        if cutoff and when < cutoff:
            continue
        side = str(parsed["direction"])
        entry = float(parsed["entry_price"])
        stop = float(parsed["stop_loss"] or 0)
        targets = sorted((float(x) for x in parsed["take_profits"]), reverse=(side == "sell"))
        if entry <= 0 or stop <= 0 or len(targets) < 2:
            continue
        key = (side, entry, tuple(targets))
        if key in seen and when - seen[key] <= DUPLICATE_WINDOW:
            continue
        seen[key] = when
        calls.append({"id": int(row["id"]), "when": when, "side": side, "entry": entry,
                      "stop": stop, "tp1": targets[0], "tp3": targets[-1],
                      "legs": len(targets)})

    print(f"calls to replay {len(calls)}\n")

    tally: dict[str, dict[str, int]] = {"tp1_stop": {}, "be_stop": {}, "exit_tp1": {}}
    gains: dict[str, float] = {"tp1_stop": 0.0, "be_stop": 0.0, "exit_tp1": 0.0,
                               "split_be": 0.0}
    tp1_reached = 0
    played = 0
    skipped = 0

    for call in calls:
        start = bisect.bisect_left(stamps, int(call["when"].timestamp() * 1000))
        if start >= len(stamps):
            skipped += 1
            continue
        long = call["side"] == "buy"
        market = bars[start][0]
        # A fill already past the first target is not a TP1 trade.
        if (long and market >= call["tp1"]) or (not long and market <= call["tp1"]):
            skipped += 1
            continue
        played += 1

        risk = abs(market - call["stop"])
        if risk <= 0:
            continue
        r_tp1 = abs(call["tp1"] - market) / risk
        r_tp3 = abs(call["tp3"] - market) / risk

        a = _walk(bars, stamps, start, call["side"], call["stop"],
                  call["tp1"], call["tp3"], after_tp1_stop=call["tp1"])
        b = _walk(bars, stamps, start, call["side"], call["stop"],
                  call["tp1"], call["tp3"], after_tp1_stop=market)
        c = _walk(bars, stamps, start, call["side"], call["stop"],
                  call["tp1"], call["tp3"], after_tp1_stop=None)

        for name, result in (("tp1_stop", a), ("be_stop", b), ("exit_tp1", c)):
            tally[name][result["outcome"]] = tally[name].get(result["outcome"], 0) + 1

        # Money: a stop before TP1 is the only loss; a stop after TP1 keeps
        # whatever the stop level was worth.
        if a["tp3"]:
            gains["tp1_stop"] += r_tp3
        elif a["outcome"] == "stopped_after_tp1":
            gains["tp1_stop"] += r_tp1
        elif a["outcome"] == "stop_before_tp1":
            gains["tp1_stop"] -= 1.0

        if b["tp3"]:
            gains["be_stop"] += r_tp3
        elif b["outcome"] == "stop_before_tp1":
            gains["be_stop"] -= 1.0

        # Half banked at TP1, half runs on a breakeven stop. This is the only
        # shape that keeps part of TP1 and still reaches for TP3.
        if b["outcome"] == "stop_before_tp1":
            gains["split_be"] -= 1.0
        elif b["tp3"]:
            gains["split_be"] += 0.5 * r_tp1 + 0.5 * r_tp3
        elif b["outcome"] != "never_reached_tp1":
            # Half banked at TP1; the runner came back to breakeven or was
            # still open at the horizon. Either way only the banked half pays.
            gains["split_be"] += 0.5 * r_tp1

        if c["tp1"]:
            gains["exit_tp1"] += r_tp1
        elif c["outcome"] == "stop_before_tp1":
            gains["exit_tp1"] -= 1.0

        if a["tp1"]:
            tp1_reached += 1

    print(f"replayed {played} calls ({skipped} skipped: no bars, or already past TP1)\n")
    print(f"reached TP1            {tp1_reached:5d}   {100*tp1_reached/played:5.1f}% of replayed\n")

    for name in ("tp1_stop", "be_stop", "exit_tp1"):
        counts = tally[name]
        tp3 = counts.get("reached_tp3", 0)
        print(f"{name}")
        for outcome, count in sorted(counts.items(), key=lambda item: -item[1]):
            print(f"    {outcome:<20} {count:5d}  {100*count/played:5.1f}%")
        share = f"{100*tp3/tp1_reached:5.1f}%" if tp1_reached else "  n/a"
        print(f"    → TP3 given TP1     {tp3:5d}  {share}")
        print(f"    mean R per call     {gains[name]/played:6.3f}\n")

    tp3_be = tally["be_stop"].get("reached_tp3", 0)
    tp3_tp1 = tally["tp1_stop"].get("reached_tp3", 0)
    print("summary — mean R per call, and how often TP1 leads to TP3")
    print(f"    {'policy':<10} {'mean R':>8} {'TP3 given TP1':>15}")
    for name, tp3 in (("tp1_stop", tp3_tp1), ("be_stop", tp3_be),
                      ("split_be", tp3_be), ("exit_tp1", 0)):
        share = f"{100*tp3/tp1_reached:5.1f}%" if tp1_reached else "  n/a"
        print(f"    {name:<10} {gains[name]/played:8.3f} {share:>15}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
