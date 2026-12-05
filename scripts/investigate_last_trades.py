"""Pull the live mirror ledger's recent trades and print their full timeline.

Read-only. Talks to the deployed service's Supabase project, not to any local
archive, so what it prints is what the running bot actually recorded.

    python scripts/investigate_last_trades.py
    python scripts/investigate_last_trades.py --limit 6
"""
from __future__ import annotations

import argparse
import json
import os
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
import sys
sys.path.insert(0, str(ROOT / "src"))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

RENDER_SERVICE = "srv-dbsaork9v7es73c6hheg"


def render_env() -> dict[str, str]:
    key = os.getenv("RENDER_API_KEY", "")
    if not key:
        raise SystemExit("RENDER_API_KEY is not set in .env")
    request = urllib.request.Request(
        f"https://api.render.com/v1/services/{RENDER_SERVICE}/env-vars?limit=100",
        headers={"Authorization": f"Bearer {key}"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return {item["envVar"]["key"]: item["envVar"]["value"]
                for item in json.load(response)}


class Rest:
    def __init__(self, env: dict[str, str]) -> None:
        self.base = env["SUPABASE_URL"].rstrip("/") + "/rest/v1/"
        secret = env["SUPABASE_SERVICE_ROLE_KEY"]
        self.headers = {"apikey": secret, "Authorization": f"Bearer {secret}"}

    def get(self, table: str, **params) -> list[dict]:
        query = urllib.parse.urlencode(params)
        request = urllib.request.Request(f"{self.base}{table}?{query}",
                                         headers=self.headers)
        with urllib.request.urlopen(request, timeout=90) as response:
            return json.load(response)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=6)
    args = parser.parse_args()

    env = render_env()
    rest = Rest(env)

    trades = rest.get("mirror_trades", select="*",
                      order="created_at.desc", limit=str(args.limit))
    print(f"=== {len(trades)} most recent mirror_trades ===\n")
    for trade in trades:
        print(f"--- trade {trade['trade_id']}  msg={trade['message_id']} "
              f"rev={trade['revision']}  {trade['symbol']} {trade['side']}")
        print(f"    state={trade['state']} legs_done={trade['legs_done']} "
              f"size={trade['size']} entry={trade['entry']} stop={trade['stop']} "
              f"cur_stop={trade.get('current_stop')}")
        print(f"    targets={trade['targets_json']}")
        print(f"    fill={trade.get('fill_price')} "
              f"order={trade.get('broker_order_id')} "
              f"pos={trade.get('broker_position_id')}")
        print(f"    plan={trade['plan_json']}")
        print(f"    note={trade.get('note')!r}")
        print(f"    created={trade['created_at']}  updated={trade['updated_at']}")
        rows = rest.get("mirror_transitions", select="*",
                        trade_id=f"eq.{trade['trade_id']}",
                        order="created_at.asc", limit="200")
        for row in rows:
            print(f"      [{row['created_at']}] {row['stage']:<22} "
                  f"{row['status']:<10} {row['detail'][:160]}")
            if row.get("payload_json"):
                print(f"          payload={str(row['payload_json'])[:300]}")
        print()

    ids = sorted({int(t["message_id"]) for t in trades if t["message_id"]})
    if ids:
        lo, hi = min(ids) - 2, max(ids) + 2
        events = rest.get("mirror_events", select="*",
                          message_id=f"gte.{lo}",
                          order="message_id.asc", limit="500")
        events = [e for e in events if int(e["message_id"]) <= hi]
        print(f"=== mirror_events {lo}..{hi} ({len(events)} rows) ===\n")
        for event in events:
            print(f"[{event['message_id']}/{event.get('revision')}] "
                  f"{event['status']:<10} {event.get('reason') or ''}")
            print(f"   posted={event.get('posted_at')} "
                  f"received={event.get('received_at')} "
                  f"key={event.get('event_key')}")
            text = (event.get("raw_text") or "").replace("\n", " | ")
            print(f"   text={text[:400]}")
            print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
