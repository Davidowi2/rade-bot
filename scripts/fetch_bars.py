"""Fetch 1-minute XAUUSD bars from the broker, in chunks, to a local CSV.

Fetched directly from TradeLocker. No stored replay input is read: the exit
question has to be answered on real paths, and the previous bar files belong to
a study whose conclusions were withdrawn.

The API caps a single request at ``max_price_history_rows`` (30,000 here), so
the range is walked in 20-day slices, which is ~28,800 minutes.

    python scripts/fetch_bars.py --days 365
"""
from __future__ import annotations

import argparse
import gzip
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

CHUNK_DAYS = 20
INSTRUMENT_ID = 4231


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=365)
    parser.add_argument("--resolution", default="1m")
    parser.add_argument("--out", default=str(ROOT / "data" / "fetched" / "bars_1m.csv.gz"))
    args = parser.parse_args()

    from rade.execution.gateway import tradelocker_gateway_from_env

    gateway = tradelocker_gateway_from_env(log=lambda line: None)
    client = gateway.client

    end = datetime.now(timezone.utc)
    start = end - timedelta(days=args.days)
    print(f"range {start:%Y-%m-%d} → {end:%Y-%m-%d} at {args.resolution}")
    print(f"max rows per request: {client.max_price_history_rows()}")

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    total = 0
    cursor = start
    with gzip.open(out, "wt", encoding="utf-8", newline="") as handle:
        handle.write("t,o,h,l,c,v\n")
        while cursor < end:
            chunk_end = min(cursor + timedelta(days=CHUNK_DAYS), end)
            frame = client.get_price_history(
                INSTRUMENT_ID,
                resolution=args.resolution,
                start_timestamp=int(cursor.timestamp() * 1000),
                end_timestamp=int(chunk_end.timestamp() * 1000),
            )
            if len(frame):
                frame.to_csv(handle, header=False, index=False)
                total += len(frame)
            print(f"  {cursor:%Y-%m-%d} +{len(frame):6d} bars  (total {total})", flush=True)
            cursor = chunk_end
            time.sleep(0.3)

    print(f"wrote {total} bars to {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
