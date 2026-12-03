"""Count how often the channel's own calls actually reach TP1, TP2 and TP3.

Fetched from Telegram by ``fetch_channel_history.py``. No archived cohort and
no replay output is read: those were withdrawn as evidence, and this question
has to be answered from what the channel posted.

The count is the trader's own reporting. A call "reaches TP3" here because he
announced TP3, not because a simulation says the price got there. Calls he
never announced are reported separately rather than assumed to have failed:
some never filled, some were stopped, and this data cannot tell them apart.

    python scripts/analyse_channel_legs.py
    python scripts/analyse_channel_legs.py --tolerance 3
"""
from __future__ import annotations

import argparse
import collections
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rade.observer.mirror_pipeline import (  # noqa: E402
    PIPS_PER_POINT,
    parse_exit_announcement,
    parse_message_signal,
)

MATCH_WINDOW = timedelta(days=14)
#: Two identical calls posted inside this window are one call.
DUPLICATE_WINDOW = timedelta(hours=6)


def _signals(rows: list[dict]) -> list[dict]:
    out: list[dict] = []
    for row in rows:
        parsed = parse_message_signal(row["text"])
        if not parsed:
            continue
        side = str(parsed["direction"])
        entry = float(parsed["entry_price"])
        targets = [float(value) for value in parsed["take_profits"]]
        if entry <= 0 or not targets:
            continue
        ordered = sorted(targets, reverse=(side == "sell"))
        out.append({
            "id": int(row["id"]),
            "date": datetime.fromisoformat(row["date"]),
            "side": side,
            "entry": entry,
            "stop": float(parsed["stop_loss"] or 0.0),
            "targets": ordered,
            "leg_pips": [round(abs(t - entry) * PIPS_PER_POINT, 2) for t in ordered],
            "key": (side, entry, tuple(ordered)),
            "max_leg": 0,
        })
    return out


def _dedupe(signals: list[dict]) -> tuple[list[dict], int]:
    kept: list[dict] = []
    last_seen: dict[tuple, datetime] = {}
    dropped = 0
    for signal in signals:
        seen = last_seen.get(signal["key"])
        if seen is not None and signal["date"] - seen <= DUPLICATE_WINDOW:
            dropped += 1
            continue
        last_seen[signal["key"]] = signal["date"]
        kept.append(signal)
    return kept, dropped


def _match(rows: list[dict], signals: list[dict], tolerance: float) -> dict:
    announcements = []
    for row in rows:
        parsed = parse_exit_announcement(row["text"])
        if not parsed:
            continue
        announcements.append({
            "id": int(row["id"]),
            "date": datetime.fromisoformat(row["date"]),
            "leg": max(parsed["legs"]),
            "pips": float(parsed["pips"]),
        })

    matched = 0
    differences: list[float] = []
    for item in announcements:
        best = None
        for signal in signals:
            if signal["id"] >= item["id"]:
                continue
            if item["date"] - signal["date"] > MATCH_WINDOW:
                continue
            if len(signal["leg_pips"]) < item["leg"]:
                continue
            difference = abs(signal["leg_pips"][item["leg"] - 1] - item["pips"])
            if difference > tolerance:
                continue
            score = (difference, -signal["id"])
            if best is None or score < best[0]:
                best = (score, signal)
        if best is None:
            continue
        matched += 1
        differences.append(best[0][0])
        signal = best[1]
        # A higher leg upgrades; a repeat of the same or a lower leg does not.
        signal["max_leg"] = max(signal["max_leg"], item["leg"])

    return {"announcements": len(announcements), "matched": matched,
            "differences": differences}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file", default=str(ROOT / "data" / "fetched" / "channel_2026-12-03.jsonl"))
    parser.add_argument("--tolerance", type=float, default=2.0)
    parser.add_argument("--since", default=None, help="ISO date, e.g. 2026-01-01")
    args = parser.parse_args()

    rows = [json.loads(line) for line in open(args.file, encoding="utf-8")]
    rows.sort(key=lambda row: row["id"])
    if args.since:
        cutoff = datetime.fromisoformat(args.since)
        if cutoff.tzinfo is None:
            cutoff = cutoff.replace(tzinfo=timezone.utc)
        rows = [row for row in rows
                if datetime.fromisoformat(row["date"]) >= cutoff]

    raw = _signals(rows)
    signals, duplicates = _dedupe(raw)
    result = _match(rows, signals, args.tolerance)

    span = f"{signals[0]['date']:%Y-%m-%d} → {signals[-1]['date']:%Y-%m-%d}" if signals else "n/a"
    print(f"messages read        {len(rows)}")
    print(f"window               {span}")
    print(f"signals parsed       {len(raw)}  ({duplicates} repeat posts collapsed)")
    print(f"exit announcements   {result['announcements']}  "
          f"({result['matched']} matched a call at ±{args.tolerance:g} pips)")
    if result["differences"]:
        diffs = sorted(result["differences"])
        print(f"match quality        median |diff| {diffs[len(diffs)//2]:.2f} pips, "
              f"90th {diffs[int(len(diffs)*0.9)]:.2f}")
    print()

    reached = collections.Counter()
    for signal in signals:
        if signal["max_leg"]:
            reached[signal["max_leg"]] += 1

    with_any = sum(reached.values())
    total = len(signals)
    three = [signal for signal in signals if len(signal["targets"]) >= 3]
    three_any = [signal for signal in three if signal["max_leg"]]

    def line(label: str, count: int, base: int) -> str:
        share = f"{100*count/base:5.1f}%" if base else "  n/a"
        return f"  {label:<26} {count:5d}   {share}"

    print(f"OF ALL {total} CALLS")
    print(line("announced at least TP1", with_any, total))
    print(line("announced at least TP2", reached[2] + reached[3], total))
    print(line("announced TP3", reached[3], total))
    print(line("no announcement at all", total - with_any, total))
    print()
    if three:
        print(f"OF THE {len(three)} CALLS WITH THREE TARGETS")
        print(line("reached TP1", len(three_any), len(three)))
        print(line("reached TP2", sum(1 for s in three if s["max_leg"] >= 2), len(three)))
        print(line("reached TP3", sum(1 for s in three if s["max_leg"] >= 3), len(three)))
        print()
        print("CONDITIONAL ON REACHING TP1")
        print(line("carried on to TP2", sum(1 for s in three_any if s["max_leg"] >= 2), len(three_any)))
        print(line("carried on to TP3", sum(1 for s in three_any if s["max_leg"] >= 3), len(three_any)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
