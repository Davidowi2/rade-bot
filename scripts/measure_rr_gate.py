"""How much of the channel does a reward:risk gate refuse?

Measured from the live ledger's own record of every parsed call - no archive, no
cohort file, no replay artefact. The gate under test is D1 rule C from
docs/35-open-decisions-and-bugs.md:

    refuse an entry when |final_target - fill| / |fill - stop| < threshold

Two things are reported separately, because they answer different questions:

* the refusal rate on the **published plan**, which is a property of the channel
  and would hold even with a perfect fill;
* the refusal rate after applying **our own measured slippage**, which is a
  property of how late the bot is.

The second is the one that matters while the delivery path is a 15-second poll.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from rade.observer.mirror_pipeline import parse_message_signal  # noqa: E402

THRESHOLDS = (0.75, 0.9, 1.0, 1.25, 1.5, 1.75, 2.0)
SLIPS = (0.0, 0.05, 0.20, 0.61, 1.16)


def load_env(path: str = ".env") -> dict[str, str]:
    out: dict[str, str] = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        key, value = s.split("=", 1)
        out[key.strip()] = value.strip().strip('"').strip("'")
    return out


def client():
    env = load_env()
    request = urllib.request.Request(
        "https://api.render.com/v1/services/srv-dbsaork9v7es73c6hheg/env-vars?limit=100",
        headers={"Authorization": f"Bearer {env['RENDER_API_KEY']}"})
    deployed = {i["envVar"]["key"]: i["envVar"]["value"]
                for i in json.load(urllib.request.urlopen(request, timeout=60))}
    base = deployed["SUPABASE_URL"].rstrip("/") + "/rest/v1/"
    headers = {"apikey": deployed["SUPABASE_SERVICE_ROLE_KEY"],
               "Authorization": f"Bearer {deployed['SUPABASE_SERVICE_ROLE_KEY']}"}

    def get(table: str, **params):
        query = urllib.parse.urlencode(params)
        req = urllib.request.Request(f"{base}{table}?{query}", headers=headers)
        return json.load(urllib.request.urlopen(req, timeout=90))

    return get


def all_events(get) -> list[dict]:
    rows: list[dict] = []
    offset = 0
    while True:
        page = get("mirror_events",
                   select="message_id,revision,status,raw_text,posted_at",
                   order="message_id.asc", limit="1000", offset=str(offset))
        rows.extend(page)
        if len(page) < 1000:
            return rows
        offset += 1000


def refused_share(calls: list[dict], threshold: float, slip: float) -> float:
    """Share refused when every fill is ``slip`` R worse than the entry."""
    refused = 0
    for c in calls:
        risk = abs(c["entry"] - c["stop"])
        reward = abs(c["final"] - c["entry"])
        reward_after = reward - slip * risk
        if reward_after <= 0:
            refused += 1
            continue
        if reward_after / (risk + slip * risk) < threshold:
            refused += 1
    return refused / len(calls) if calls else 0.0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--threshold", type=float, default=0.9)
    args = ap.parse_args()

    get = client()
    events = all_events(get)

    calls: dict[int, dict] = {}
    for row in events:
        if row["status"] != "paper_intent":
            continue
        mid = int(row["message_id"])
        if mid in calls:
            continue
        parsed = parse_message_signal(row.get("raw_text"))
        if not parsed:
            continue
        targets = parsed.get("take_profits") or []
        if len(targets) < 2:
            continue
        entry = float(parsed["entry_price"])
        stop = float(parsed["stop_loss"])
        final = float(targets[-1])
        if parsed["direction"] == "buy" and not (stop < entry < final):
            continue
        if parsed["direction"] == "sell" and not (final < entry < stop):
            continue
        risk = abs(entry - stop)
        reward = abs(final - entry)
        if risk <= 0 or reward <= 0:
            continue
        calls[mid] = {"message_id": mid, "side": parsed["direction"],
                      "entry": entry, "stop": stop, "final": final,
                      "r": reward / risk}

    ordered = [calls[k] for k in sorted(calls)]
    n = len(ordered)
    print(f"parsed calls with a full ladder: {n}")
    if not n:
        return 1

    values = sorted(c["r"] for c in ordered)
    print(f"published reward:risk  median {statistics.median(values):.2f}  "
          f"mean {statistics.mean(values):.2f}  min {values[0]:.2f}  "
          f"max {values[-1]:.2f}")

    print("\npublished reward:risk distribution")
    for lo, hi in ((0, 1.0), (1.0, 1.5), (1.5, 2.0), (2.0, 2.5),
                   (2.5, 3.0), (3.0, 99)):
        count = sum(1 for v in values if lo <= v < hi)
        label = f"{lo:.1f}-{hi:.1f}" if hi < 99 else f"{lo:.1f}+"
        print(f"  {label:<9} {count:>4}  {count / n * 100:5.1f}%  "
              + "#" * round(count / n * 60))

    # -- our own fills ----------------------------------------------------
    trades = get("mirror_trades",
                 select="message_id,entry,stop,fill_price,side,targets_json",
                 fill_price="not.is.null", order="created_at.desc", limit="200")
    slips: list[float] = []
    past_tp1 = 0
    measured = 0
    for t in trades:
        try:
            entry = float(t["entry"])
            fill = float(t["fill_price"])
            stop = float(t["stop"])
            targets = t.get("targets_json") or []
            if isinstance(targets, str):
                targets = json.loads(targets)
            first = float(targets[0])
        except (TypeError, ValueError, KeyError, IndexError):
            continue
        risk = abs(entry - stop)
        if risk <= 0:
            continue
        measured += 1
        adverse = (fill - entry) if t["side"] == "buy" else (entry - fill)
        slips.append(adverse / risk)
        if (fill >= first) if t["side"] == "buy" else (fill <= first):
            past_tp1 += 1

    print(f"\nour own fills with a measurable entry: {measured}")
    if slips:
        s = sorted(slips)
        print("  slippage in R (adverse positive): "
              + ", ".join(f"{v:+.2f}" for v in s))
        print(f"  median {statistics.median(s):+.2f}R  "
              f"mean {statistics.mean(s):+.2f}R  worst {s[-1]:+.2f}R")
    if measured:
        print(f"  filled at or past TP1: {past_tp1}/{measured} "
              f"({past_tp1 / measured * 100:.0f}%)")

    # -- the gate as a function of latency --------------------------------
    print("\nrefused, by threshold (rows) and slippage in R (columns)")
    header = "  threshold |" + "".join(f"{s:>8.2f}" for s in SLIPS)
    print(header)
    print("  " + "-" * (len(header) - 2))
    for threshold in THRESHOLDS:
        cells = "".join(f"{refused_share(ordered, threshold, s) * 100:7.1f}%"
                        for s in SLIPS)
        print(f"  {threshold:9.2f} |{cells}")

    # -- the chosen threshold ---------------------------------------------
    for slip, name in ((0.0, "a perfect fill"), (0.05, "a 0.05R fill"),
                       (0.20, "a 0.20R fill"), (0.61, "today's median fill"),
                       (1.16, "today's worst fill")):
        share = refused_share(ordered, args.threshold, slip)
        print(f"\nat r < {args.threshold:.2f} with {name}: "
              f"refused {share * 100:.1f}%  ({share * 10:.1f} of every 10)  "
              f"kept {n - round(share * n)} of {n}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
