"""What a ratcheting stop would have paid, walked bar by bar.

The operator's complaint is that a trade which runs into profit gives it all
back: the stop sits at breakeven from the first target until the second, so a
call that reaches +0.7R and turns round ends at zero. That is a property of the
*path*, not of which target printed, so it cannot be scored from the shadow
summary - it needs the broker's bars.

For every call the shadow observer resolved this replays the broker's own
1-minute bars from the minute the call was posted and walks a four-point path
through each one, applying every stop rule exactly when the path reaches it.

The intrabar path is an assumption, so it is not hidden: ``--mode`` selects

  ohlc      open -> low -> high -> close on an up bar, open -> high -> low ->
            close on a down bar. The usual reconstruction; unbiased on average.
  adverse   the move against the position comes first in every bar. The
            pessimistic case.
  favourable the move for the position comes first. The optimistic case.

A policy is only worth shipping if it wins under all three. Anything that wins
under one and loses under another is an artefact of the assumption.

    python scripts/measure_trailing_stops.py --mode ohlc
    python scripts/measure_trailing_stops.py --mode adverse --refresh
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

try:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
except Exception:  # pragma: no cover
    pass

CACHE = ROOT / "tmp_bars_cache.json"


def path_for(bar, buy: bool, mode: str) -> tuple[float, float, float, float]:
    """The four prices this bar is assumed to have visited, in order."""
    _t, o, hi, lo, c = bar
    if mode == "adverse":
        return (o, lo, hi, c) if buy else (o, hi, lo, c)
    if mode == "favourable":
        return (o, hi, lo, c) if buy else (o, lo, hi, c)
    return (o, lo, hi, c) if c >= o else (o, hi, lo, c)


def walk(side: str, bars, entry: float, stop: float, targets: list[float],
         *, mode: str = "ohlc", breakeven_at_tp1: bool = False,
         stop_at_tp2: bool = False, engage: float | None = None,
         giveback: float = 0.5, close_at_tp1: bool = False,
         close_at_tp2: bool = False, trail_r: float | None = None,
         bank_at: float | None = None,
         ratchet: list[tuple[float, float]] | None = None) -> dict:
    """Walk one position through the bars and return where it ended.

    ``engage`` is in R: below it the stop it already carries applies.
    ``giveback`` is the share of the achieved move handed back to the market,
    so 0.5 keeps half of the best profit the trade ever showed.
    """
    buy = side == "buy"
    risk = abs(entry - stop)
    if risk <= 0:
        return {"r": 0.0, "how": "no risk distance", "best_r": 0.0}

    final = float(targets[-1])
    level = float(stop)
    best = entry
    best_r = 0.0

    def reached(price: float, target: float) -> bool:
        return price >= target if buy else price <= target

    def value(price: float) -> float:
        return ((price - entry) if buy else (entry - price)) / risk

    for bar in bars:
        for price in path_for(bar, buy, mode):
            # 1. the stop as it stands, against this point of the path
            if (price <= level) if buy else (price >= level):
                return {"r": value(level), "how": "stop", "best_r": best_r}

            # 2. the best price this trade has seen
            best = max(best, price) if buy else min(best, price)
            best_r = max(best_r, value(best))

            # 3. a policy that closes the whole lot at an intermediate target
            if close_at_tp1 and reached(price, targets[0]):
                return {"r": value(targets[0]), "how": "tp1", "best_r": best_r}
            if close_at_tp2 and len(targets) > 1 and reached(price, targets[1]):
                return {"r": value(targets[1]), "how": "tp2", "best_r": best_r}

            # 4. the final target
            if reached(price, final):
                return {"r": value(final), "how": "final", "best_r": best_r}

            # 5. the stop the policy calls for at this best price
            candidate = level
            if breakeven_at_tp1 and reached(best, targets[0]):
                candidate = max(candidate, entry) if buy else min(candidate, entry)
            if stop_at_tp2 and len(targets) > 1 and reached(best, targets[1]):
                t2 = targets[1]
                candidate = max(candidate, t2) if buy else min(candidate, t2)
            achieved = (best - entry) if buy else (entry - best)

            # a policy that banks the whole lot at a fixed profit
            if bank_at is not None and achieved >= bank_at * risk:
                return {"r": value(price), "how": "bank", "best_r": best_r}

            candidate = level
            if breakeven_at_tp1 and reached(best, targets[0]):
                candidate = max(candidate, entry) if buy else min(candidate, entry)
            if stop_at_tp2 and len(targets) > 1 and reached(best, targets[1]):
                t2 = targets[1]
                candidate = max(candidate, t2) if buy else min(candidate, t2)
            if engage is not None:
                if achieved >= engage * risk:
                    trail = (best - giveback * achieved) if buy else (best + giveback * achieved)
                    candidate = max(candidate, trail) if buy else min(candidate, trail)
            if trail_r is not None:
                if achieved >= (engage or 0.0) * risk:
                    trail = ((best - trail_r * risk) if buy
                             else (best + trail_r * risk))
                    candidate = max(candidate, trail) if buy else min(candidate, trail)
            if ratchet:
                for trigger, lock in ratchet:
                    if achieved >= trigger * risk and lock < trigger:
                        level_price = (entry + lock * risk) if buy else (entry - lock * risk)
                        candidate = (max(candidate, level_price) if buy
                                     else min(candidate, level_price))

            # A stop cannot be placed in front of the market. Asking for one
            # means the position closes here, at the price the market is at -
            # not at the level the policy wished for. Booking the wish is how a
            # sweep invents a policy that pays on every call.
            if (candidate >= price) if buy else (candidate <= price):
                return {"r": value(price), "how": "stop_at_market", "best_r": best_r}
            level = candidate

    # horizon reached with the position still open: mark to the last close
    return {"r": value(bars[-1][4]), "how": "open", "best_r": best_r}


POLICIES: list[tuple[str, dict]] = [
    ("discrete (live now)", dict(breakeven_at_tp1=True, stop_at_tp2=True)),
    ("hold to final (old)", dict(breakeven_at_tp1=True)),
    ("no stop move at all", dict()),
    ("close all at TP1", dict(close_at_tp1=True)),
    ("close all at TP2", dict(close_at_tp2=True)),
    ("trail 0.5R, give 1/2", dict(engage=0.5, giveback=0.5)),
    ("trail 0.3R, give 1/2", dict(engage=0.3, giveback=0.5)),
    ("trail 0.3R, give 1/3", dict(engage=0.3, giveback=1/3)),
    ("trail 0.2R, give 1/3", dict(engage=0.2, giveback=1/3)),
    ("trail 0.1R, give 1/3", dict(engage=0.1, giveback=1/3)),
    ("combo 0.5R, give 1/2", dict(breakeven_at_tp1=True, stop_at_tp2=True,
                                  engage=0.5, giveback=0.5)),
    ("combo 0.3R, give 1/2", dict(breakeven_at_tp1=True, stop_at_tp2=True,
                                  engage=0.3, giveback=0.5)),
    ("combo 0.3R, give 1/3", dict(breakeven_at_tp1=True, stop_at_tp2=True,
                                  engage=0.3, giveback=1/3)),
    ("combo 0.2R, give 1/3", dict(breakeven_at_tp1=True, stop_at_tp2=True,
                                  engage=0.2, giveback=1/3)),
]


def load_calls() -> list[dict]:
    from rade.observer.store import make_ledger
    ledger = make_ledger()
    until = datetime.now().astimezone()
    rows = ledger.shadow_rows(since=until - timedelta(days=30), until=until)
    out = []
    for row in rows:
        s = row.get("shadow") or {}
        if not s.get("resolved") or not s.get("targets"):
            continue
        side = str(s["side"])
        out.append({
            "message_id": s.get("message_id"),
            "posted_at": s["posted_at"],
            "side": side,
            "entry": float(s["our_fill"]),
            "stop": float(s["stop"]),
            "targets": sorted([float(t) for t in s["targets"]], reverse=(side == "sell")),
        })
    out.sort(key=lambda c: c["posted_at"])
    return out


def bars_for(gateway, call: dict, hours: int, refresh: bool) -> list:
    cache = {}
    if CACHE.exists() and not refresh:
        try:
            cache = json.loads(CACHE.read_text(encoding="utf-8"))
        except Exception:
            cache = {}
    key = f"{call['message_id']}_{hours}"
    if key in cache:
        return [(datetime.fromisoformat(b[0]), *b[1:]) for b in cache[key]]
    from measure_exit_strategies import _bars
    start = datetime.fromisoformat(call["posted_at"])
    raw = _bars(gateway, start - timedelta(minutes=2), start + timedelta(hours=hours))
    cache[key] = [[b[0].isoformat(), b[1], b[2], b[3], b[4]] for b in raw]
    CACHE.write_text(json.dumps(cache), encoding="utf-8")
    return raw


def grid(calls, args, point_value: float) -> int:
    """Sweep the trail parameters and report each one under all three paths.

    A setting is only worth shipping if it is positive under every intrabar
    assumption. Anything that depends on the assumption is not a finding.
    """
    from rade.execution.gateway import tradelocker_gateway_from_env
    gateway = tradelocker_gateway_from_env()

    prepared = []
    for call in calls:
        bars = bars_for(gateway, call, args.hours, args.refresh)
        if bars:
            prepared.append((call, bars))
    if not prepared:
        print("no bars")
        return 1

    modes = ("ohlc", "adverse", "favourable")

    def score(kwargs) -> tuple[dict[str, float], float]:
        means, totals, medians = {}, 0.0, {}
        for mode in modes:
            vals = [walk(c["side"], b, c["entry"], c["stop"], c["targets"],
                         mode=mode, **kwargs)["r"] for c, b in prepared]
            means[mode] = statistics.mean(vals)
            medians[mode] = statistics.median(vals)
            totals += sum(vals)
        wins = [walk(c["side"], b, c["entry"], c["stop"], c["targets"],
                     mode="ohlc", **kwargs)["r"] for c, b in prepared]
        return {"means": means, "medians": medians,
                "win": sum(1 for x in wins if x > 0.02) / len(wins),
                "loss": sum(1 for x in wins if x < -0.02) / len(wins)}, totals

    settings: list[tuple[str, dict]] = [
        ("live (breakeven @TP1)", dict(breakeven_at_tp1=True, stop_at_tp2=True)),
        ("no stop move", dict()),
    ]
    for bank in (0.3, 0.5, 0.7, 1.0):
        settings.append((f"bank at {bank:g}R", dict(bank_at=bank)))
    for engage in (0.0, 0.3, 0.5):
        for dist in (0.2, 0.3, 0.4, 0.5, 0.6):
            settings.append((f"trail {dist:g}R behind, from {engage:g}R",
                             dict(trail_r=dist, engage=engage)))
    for trig in (0.3, 0.5, 0.7):
        for frac in (0.33, 0.5, 0.67):
            steps = [(trig + i * trig, (trig + i * trig) * frac) for i in range(4)]
            settings.append((f"ratchet {trig:g}R lock {frac:.2f}",
                             dict(ratchet=steps)))

    print(f"calls {len(prepared)}   ${point_value:.2f}/point at {args.lots} lots")
    print(f"{'setting':<26}{'ohlc':>8}{'adverse':>9}{'favour':>9}"
          f"{'med ohlc':>10}{'wins':>7}{'loss':>7}")
    print("-" * 76)
    rows = []
    for name, kwargs in settings:
        s, total = score(kwargs)
        m = s["means"]
        rows.append((min(m.values()), m, s["medians"]["ohlc"], name, s))
        print(f"  {name:<24}{m['ohlc']:>+8.3f}{m['adverse']:>+9.3f}{m['favourable']:>+9.3f}"
              f"{s['medians']['ohlc']:>+10.3f}{s['win']:>7.0%}{s['loss']:>7.0%}")
    print()
    print("most robust (best worst-case across the three paths):")
    for worst, m, med, name, s in sorted(rows, reverse=True)[:6]:
        print(f"  {name:<24} worst {worst:>+7.3f}   median {med:>+6.3f}   "
              f"wins {s['win']:>4.0%}  losses {s['loss']:>4.0%}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hours", type=int, default=8)
    parser.add_argument("--mode", default="ohlc", choices=("ohlc", "adverse", "favourable"))
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--lots", type=float, default=0.02)
    parser.add_argument("--calls", default="", help="comma-separated message ids")
    parser.add_argument("--grid", action="store_true",
                        help="sweep trail and ratchet parameters")
    args = parser.parse_args()

    from rade.execution.gateway import tradelocker_gateway_from_env
    gateway = tradelocker_gateway_from_env()
    point_value = 2.0 * (args.lots / 0.02)

    calls = load_calls()
    if args.calls:
        wanted = {int(x) for x in args.calls.split(",") if x.strip()}
        calls = [c for c in calls if c["message_id"] in wanted]
    if not calls:
        print("no resolved calls in the window")
        return 1

    if args.grid:
        return grid(calls, args, point_value)

    print(f"resolved calls: {len(calls)}  ({calls[0]['posted_at'][:10]} -> {calls[-1]['posted_at'][:10]})")
    print(f"intrabar path: {args.mode}   horizon {args.hours}h   "
          f"${point_value:.2f}/point at {args.lots} lots")
    print()

    results: dict[str, list[float]] = {name: [] for name, _ in POLICIES}
    best_available: list[float] = []
    detail = []

    for call in calls:
        bars = bars_for(gateway, call, args.hours, args.refresh)
        if not bars:
            continue
        row = {"call": call, "r": {}}
        for name, kwargs in POLICIES:
            out = walk(call["side"], bars, call["entry"], call["stop"],
                       call["targets"], mode=args.mode, **kwargs)
            results[name].append(out["r"])
            row["r"][name] = (out["r"], out["how"])
        ref = walk(call["side"], bars, call["entry"], call["stop"],
                   call["targets"], mode=args.mode)
        best_available.append(ref["best_r"])
        detail.append(row)

    n = len(detail)
    print(f"{'policy':<24}{'mean R':>8}{'median':>9}{'wins':>7}{'loss':>7}"
          f"{'worst':>8}{'total R':>9}{'total $':>10}")
    print("-" * 90)
    ranked = []
    for name, _ in POLICIES:
        v = results[name]
        mean, median = statistics.mean(v), statistics.median(v)
        wins = sum(1 for x in v if x > 0.02) / len(v)
        losses = sum(1 for x in v if x < -0.02) / len(v)
        print(f"  {name:<22}{mean:>+8.3f}{median:>+9.3f}{wins:>7.0%}{losses:>7.0%}"
              f"{min(v):>+8.2f}{sum(v):>+9.2f}{sum(v)*point_value:>+10.2f}")
        ranked.append((mean, median, name))
    print("-" * 90)
    print(f"  {'best available':<22}{statistics.mean(best_available):>+8.3f}"
          f"{statistics.median(best_available):>+9.3f}{'':>7}{'':>7}"
          f"{min(best_available):>+8.2f}{sum(best_available):>+9.2f}"
          f"{sum(best_available)*point_value:>+10.2f}")

    print()
    print("where the live policy loses the most, and what a trail would have kept:")
    live = "discrete (live now)"
    trail = "combo 0.3R, give 1/2"
    for row in sorted(detail, key=lambda d: d["r"][live][0])[:8]:
        c = row["call"]
        lr, lhow = row["r"][live]
        tr, _ = row["r"][trail]
        print(f"  {c['posted_at'][:16]}  {c['side']:<4} fill {c['entry']:>8.2f} "
              f"stop {c['stop']:>8.2f}  live {lr:>+6.2f}R ({lhow:<8}) "
              f"trail {tr:>+6.2f}R")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
