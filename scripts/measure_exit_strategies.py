"""Measure what each exit strategy would have paid, from the broker's own bars.

Read-only: it logs in, reads price history and the ledger, and prints. No order
is placed and no position is touched.

The question this answers is the operator's: does the bot have a profitable exit
strategy? It reconstructs the price path of every filled trade from 1-minute
bars and asks, for each one, what four different exits would have paid:

  hold_to_final   what runs today: hold in full, stop to breakeven at TP1,
                  close everything at the final target
  all_at_tp1      take the whole position off at the first target
  half_at_tp1     take half at TP1, let the rest run to the final target with
                  the stop to breakeven
  thirds          a third at each target

Every figure is in dollars at the account's own contract size, so the four are
directly comparable.

    python scripts/measure_exit_strategies.py
"""
from __future__ import annotations

import json
import statistics
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

from rade.execution.gateway import tradelocker_gateway_from_env  # noqa: E402

POINT_VALUE = 2.0  # $ per point at 0.02 lot with 100 units/lot
LOTS = 0.02


def _env() -> dict[str, str]:
    out: dict[str, str] = {}
    for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _deployed() -> dict[str, str]:
    env = _env()
    tok = env["RENDER_API_KEY"]
    req = urllib.request.Request(
        "https://api.render.com/v1/services/srv-dbsaork9v7es73c6hheg/env-vars?limit=100",
        headers={"Authorization": f"Bearer {tok}"},
    )
    body = json.load(urllib.request.urlopen(req, timeout=60))
    return {i["envVar"]["key"]: i["envVar"]["value"] for i in body}


def _ledger_trades() -> list[dict]:
    dep = _deployed()
    base = dep["SUPABASE_URL"].rstrip("/") + "/rest/v1/"
    hdr = {
        "apikey": dep["SUPABASE_SERVICE_ROLE_KEY"],
        "Authorization": f"Bearer {dep['SUPABASE_SERVICE_ROLE_KEY']}",
    }
    url = (base + "mirror_trades?select=trade_id,side,entry,stop,fill_price,"
           "targets_json,state,created_at,updated_at&fill_price=not.is.null"
           "&order=created_at.asc&limit=200")
    req = urllib.request.Request(url, headers=hdr)
    return json.load(urllib.request.urlopen(req, timeout=60))


def _bars(gateway, start: datetime, end: datetime):
    """1-minute bars covering [start, end], as a list of (t, o, h, l, c)."""
    df = gateway.client.get_price_history(
        gateway.spec().instrument_id,
        resolution="1m",
        start_timestamp=int(start.timestamp() * 1000),
        end_timestamp=int(end.timestamp() * 1000),
    )
    if df is None or len(df) == 0:
        return []
    cols = {c.lower(): c for c in df.columns}
    tcol = cols.get("t") or cols.get("timestamp") or cols.get("time")
    out = []
    for _, row in df.iterrows():
        t = row[tcol]
        ts = t / 1000.0 if isinstance(t, (int, float)) and t > 1e11 else t
        out.append((
            datetime.fromtimestamp(ts, tz=timezone.utc),
            float(row[cols["o"]]), float(row[cols["h"]]),
            float(row[cols["l"]]), float(row[cols["c"]]),
        ))
    out.sort(key=lambda b: b[0])
    return out


def _walk(side: str, bars, stop: float, targets: list[float]):
    """First touch of the stop and of each target, bar by bar.

    Returns (hit, index) for the stop and a list of (hit, index) per target,
    where index is the bar number. Conservative: within a bar the stop is
    assumed to be touched before a target, because the bar does not say which
    came first and assuming the worse one keeps the comparison honest.
    """
    stop_hit = None
    target_hits: list[int | None] = [None] * len(targets)
    for i, (_, _o, hi, lo, _c) in enumerate(bars):
        if side == "buy":
            if stop_hit is None and lo <= stop:
                stop_hit = i
            for k, tgt in enumerate(targets):
                if target_hits[k] is None and hi >= tgt:
                    target_hits[k] = i
        else:
            if stop_hit is None and hi >= stop:
                stop_hit = i
            for k, tgt in enumerate(targets):
                if target_hits[k] is None and lo <= tgt:
                    target_hits[k] = i
        if stop_hit is not None and all(x is not None for x in target_hits):
            break
    return stop_hit, target_hits


def _reached_before_target(target_idx, stop_idx) -> bool:
    if target_idx is None:
        return False
    if stop_idx is None:
        return True
    return target_idx < stop_idx


def main() -> int:
    gateway = tradelocker_gateway_from_env()
    spec = gateway.spec()
    print(f"instrument {spec.instrument_id}  contract {spec.contract_units_per_lot}"
          f"  point value ${POINT_VALUE:.2f} at {LOTS} lot")
    print()

    trades = [t for t in _ledger_trades() if t.get("targets_json")]
    print(f"filled trades in the ledger: {len(trades)}")
    print()

    header = (f"{'date':<11}{'side':<5}{'r@fill':>7}{'tp1':>7}{'tp2':>7}{'tp3':>7}"
              f"{'final':>8}{'hold':>9}{'allTP1':>9}{'half':>9}{'thirds':>9}")
    print(header)
    print("-" * len(header))

    totals = {"hold": 0.0, "alltp1": 0.0, "half": 0.0, "thirds": 0.0}
    per_trade = []

    for t in trades:
        side = t["side"]
        fill = float(t["fill_price"])
        stop = float(t["stop"])
        tgts = [float(x) for x in t["targets_json"]]
        if len(tgts) < 3:
            tgts = tgts + [tgts[-1]] * (3 - len(tgts))
        final = tgts[2]

        start = datetime.fromisoformat(t["created_at"]) - timedelta(minutes=2)
        # End at the moment the position actually closed, plus a minute for the
        # manager's reconcile tick. A wider window would count a target that
        # printed after the trade was already out, which flatters every policy
        # that holds longer - exactly the comparison being made.
        end = datetime.fromisoformat(t["updated_at"]) + timedelta(minutes=1)
        try:
            bars = _bars(gateway, start, end)
        except Exception as exc:
            print(f"{t['created_at'][:10]:<11} bars unreadable: {exc}")
            continue
        if not bars:
            print(f"{t['created_at'][:10]:<11} no bars returned")
            continue

        stop_hit, thits = _walk(side, bars, stop, [tgts[0], tgts[1], tgts[2]])
        tp1 = _reached_before_target(thits[0], stop_hit)
        tp2 = _reached_before_target(thits[1], stop_hit)
        tp3 = _reached_before_target(thits[2], stop_hit)

        def move(a: float, b: float) -> float:
            """Signed favourable move a -> b, in points."""
            return (b - a) if side == "buy" else (a - b)

        r_fill = move(fill, final) / abs(fill - stop)

        # hold_to_final: stop to breakeven once TP1 prints; close at final.
        if tp3:
            hold = move(fill, final) * POINT_VALUE
        elif tp1:
            # TP1 printed, stop moved to the fill. Whether the stop was touched
            # afterwards is not visible in the bar order once TP1 is in, so
            # treat it as a breakeven exit - the most the policy can promise.
            hold = 0.0
        else:
            hold = move(fill, stop) * POINT_VALUE

        # all_at_tp1
        alltp1 = (move(fill, tgts[0]) * POINT_VALUE) if tp1 else (move(fill, stop) * POINT_VALUE)

        # half_at_tp1: half off at TP1, rest to final with the stop to breakeven
        if tp1:
            half = 0.5 * move(fill, tgts[0]) * POINT_VALUE
            half += 0.5 * (move(fill, final) * POINT_VALUE if tp3 else 0.0)
        else:
            half = move(fill, stop) * POINT_VALUE

        # thirds: a third at each target, remainder stopped at breakeven
        thirds = 0.0
        if not tp1:
            thirds = move(fill, stop) * POINT_VALUE
        else:
            thirds += (1 / 3) * move(fill, tgts[0]) * POINT_VALUE
            if tp2:
                thirds += (1 / 3) * move(fill, tgts[1]) * POINT_VALUE
            if tp3:
                thirds += (1 / 3) * move(fill, tgts[2]) * POINT_VALUE

        for k, v in (("hold", hold), ("alltp1", alltp1), ("half", half), ("thirds", thirds)):
            totals[k] += v
        per_trade.append({"hold": hold, "alltp1": alltp1, "half": half, "thirds": thirds})

        print(f"{t['created_at'][:10]:<11}{side:<5}{r_fill:>7.2f}"
              f"{'Y' if tp1 else '.':>7}{'Y' if tp2 else '.':>7}{'Y' if tp3 else '.':>7}"
              f"{final:>8.0f}{hold:>9.2f}{alltp1:>9.2f}{half:>9.2f}{thirds:>9.2f}")

    print("-" * len(header))
    n = len(per_trade)
    if not n:
        print("no trades could be measured")
        return 1
    print(f"{'TOTAL':<11}{'':<5}{'':<7}{'':<7}{'':<7}{'':<7}{'':<8}"
          f"{totals['hold']:>9.2f}{totals['alltp1']:>9.2f}"
          f"{totals['half']:>9.2f}{totals['thirds']:>9.2f}")
    print()
    print(f"per trade over {n} trades:")
    for k in ("hold", "alltp1", "half", "thirds"):
        vals = [p[k] for p in per_trade]
        wins = sum(1 for v in vals if v > 0)
        print(f"  {k:<8} mean {totals[k]/n:>8.2f}   median {statistics.median(vals):>8.2f}"
              f"   wins {wins}/{n}   worst {min(vals):>8.2f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
