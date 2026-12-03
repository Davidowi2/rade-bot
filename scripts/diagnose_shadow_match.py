"""Replay production shadow rows through the real matcher.

Reads the live ledger through PostgREST (never an archive), seeds a local
SQLite ledger with the same ``received_at`` values, then feeds each recorded
exit announcement to ``ShadowObserver._record_exit`` in message-id order.

The point is to separate "the trader never announced it" from "we had the
announcement and failed to attribute it".
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rade.observer.mirror_pipeline import (  # noqa: E402
    SQLiteIntentLedger,
    parse_exit_announcement,
)
from rade.observer.shadow import ShadowObserver  # noqa: E402


def _render_env() -> dict[str, str]:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
    key = os.getenv("RENDER_API_KEY")
    if not key:
        raise SystemExit("RENDER_API_KEY is not set")
    request = urllib.request.Request(
        "https://api.render.com/v1/services/srv-dbsaork9v7es73c6hheg/env-vars?limit=100",
        headers={"Authorization": f"Bearer {key}"},
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        items = json.load(response)
    return {item["envVar"]["key"]: item["envVar"]["value"] for item in items}


def _rows(env: dict[str, str]) -> list[dict]:
    base = env["SUPABASE_URL"].rstrip("/") + "/rest/v1/mirror_events"
    secret = env["SUPABASE_SERVICE_ROLE_KEY"]
    headers = {"apikey": secret, "Authorization": f"Bearer {secret}"}
    query = urllib.parse.urlencode({
        "select": "event_key,message_id,posted_at,received_at,status,shadow_json",
        "shadow_json": "not.is.null",
        "order": "message_id.asc",
        "limit": "2000",
    })
    request = urllib.request.Request(f"{base}?{query}", headers=headers)
    with urllib.request.urlopen(request, timeout=90) as response:
        return json.load(response)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--messages", default="data/fetched/channel_2026-12-03.jsonl")
    args = parser.parse_args()

    env = _render_env()
    rows = _rows(env)
    calls = [row for row in rows if row.get("shadow_json")]
    print(f"shadow rows in the live ledger: {len(calls)}")

    database = Path("/tmp/shadow_replay.sqlite")
    database.unlink(missing_ok=True)
    ledger = SQLiteIntentLedger(database)
    # Seed: the shadow payload exactly as production holds it, with the
    # production receive timestamps so the window behaves as it really did.
    with ledger._connect() as con:  # noqa: SLF001 - diagnostic only
        for row in calls:
            con.execute(
                """INSERT INTO mirror_events
                   (event_key, channel, message_id, revision, posted_at,
                    received_at, text_sha256, raw_text, status, reason,
                    signal_json, intent_json, source, shadow_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (row["event_key"], "xauusd-signals", int(row["message_id"]), 0,
                 row["posted_at"], row["received_at"], "0" * 64, "",
                 "paper_intent", "seeded for diagnosis", None, None, "live",
                 json.dumps(row["shadow_json"], sort_keys=True)),
            )

    channel = [json.loads(line) for line in open(ROOT / args.messages, encoding="utf-8")]
    channel.sort(key=lambda item: item["id"])

    observer = ShadowObserver(ledger)
    print()
    print(f"{'call':>6}  {'posted':<19} {'targets':<24} result")
    print("-" * 78)
    before = {int(row["message_id"]): row["shadow_json"].get("resolved") for row in calls}

    for message in channel:
        parsed = parse_exit_announcement(message["text"])
        if not parsed:
            continue
        envelope = _Envelope(
            message_id=int(message["id"]),
            posted_at=datetime.fromisoformat(message["date"]),
            text=message["text"],
        )
        result = _Result(
            status="exit_announcement",
            signal={"legs": parsed["legs"], "pips": parsed["pips"]},
            event_key=f"ann-{message['id']}",
        )
        outcome = observer.observe(result, envelope)
        if message["id"] in (19562, 19568, 19573, 19578, 19580, 19586):
            print(f"  ann {message['id']} legs={parsed['legs']} pips={parsed['pips']} "
                  f"posted={message['date'][11:19]} -> "
                  f"{'matched' if outcome else 'no match'}")

    after = {}
    for row in calls:
        current = ledger.get_shadow(row["event_key"]) or {}
        after[int(row["message_id"])] = current

    resolved_now = 0
    for row in calls:
        mid = int(row["message_id"])
        shadow = after[mid]
        mark = "resolved" if shadow.get("resolved") else "UNRESOLVED"
        if shadow.get("resolved") and not before[mid]:
            resolved_now += 1
            mark += "  <- newly resolved in replay"
        print(f"{mid:>6}  {row['posted_at'][:19]:<19} "
              f"{str(shadow.get('targets')):<24} "
              f"leg={shadow.get('announced_leg')} "
              f"pips={shadow.get('announced_pips')}  {mark}")

    print()
    print(f"newly resolved by the replay: {resolved_now} of {len(calls)}")
    return 0


class _Envelope:
    def __init__(self, *, message_id: int, posted_at: datetime, text: str) -> None:
        self.message_id = message_id
        self.posted_at = posted_at
        self.text = text
        self.channel = "xauusd-signals"
        self.revision = 0
        self.received_at = posted_at


class _Result:
    def __init__(self, *, status: str, signal: dict, event_key: str) -> None:
        self.status = status
        self.signal = signal
        self.event_key = event_key
        self.duplicate = False


if __name__ == "__main__":
    raise SystemExit(main())
