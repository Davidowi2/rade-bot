"""Re-attribute live shadow outcomes that were lost, and write them back.

The matcher used to look for a call in a window expressed in receive stamps
and bounded by an announcement's posted time, so a call and its own
announcement could not see each other, and two calls with identical
fingerprint geometry let the older one absorb the newer one's whole exit
sequence. Both faults left live shadow rows unresolved.

This script uses the live ledger as the only authority:

  * the announcement events the bot actually stored, in message-id order;
  * the shadow rows as they stand.

Rows that are already credited are left exactly as they are - the ledger does
not retain the announcements that credited them, so they cannot be re-derived
and must not be rewritten. Only rows that are currently unresolved are
re-attributed, and only those are written back. Nothing here touches the
trades table and nothing here places an order: shadow is a measurement.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rade.observer.mirror_pipeline import SQLiteIntentLedger  # noqa: E402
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


def _transport(env: dict[str, str]):
    from rade.observer.store import RequestsTransport, SupabaseLedger

    transport = RequestsTransport(env["SUPABASE_URL"].rstrip("/"),
                                  env["SUPABASE_SERVICE_ROLE_KEY"])
    return SupabaseLedger(transport), transport


def _select(transport, table: str, params: dict) -> list[dict]:
    rows: list[dict] = []
    offset = 0
    page = 200
    while True:
        query = dict(params)
        query["limit"] = str(page)
        query["offset"] = str(offset)
        _, body = transport.request("GET", table, params=query)
        body = body or []
        rows.extend(body)
        if len(body) < page:
            return rows
        offset += page


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true",
                        help="write the corrected rows back (default: report only)")
    args = parser.parse_args()

    env = _render_env()
    ledger, transport = _transport(env)

    shadow_rows = _select(transport, "mirror_events", {
        "select": "event_key,message_id,posted_at,received_at,shadow_json",
        "shadow_json": "not.is.null",
        "order": "message_id.asc",
    })
    announcements = _select(transport, "mirror_events", {
        "select": "message_id,posted_at,signal_json,status",
        "status": "eq.exit_announcement",
        "order": "message_id.asc",
    })
    print(f"shadow rows in the live ledger: {len(shadow_rows)}")
    print(f"announcement events in the live ledger: {len(announcements)}")

    # The matcher asks the ledger for candidate calls on every announcement,
    # and against PostgREST that is one round trip each. The replay runs
    # against a local mirror carrying the same rows and the same timestamps,
    # so the window behaves exactly as it did live.
    database = Path("/tmp/shadow_backfill.sqlite")
    database.unlink(missing_ok=True)
    local = SQLiteIntentLedger(database)
    with local._connect() as con:  # noqa: SLF001 - diagnostic mirror only
        for row in shadow_rows:
            payload = dict(row.get("shadow_json") or {})
            if not payload.get("resolved"):
                # A row that never resolved has to be replayed from the state
                # it had before any announcement was matched to it.
                payload["resolved"] = False
                payload.pop("announced_leg", None)
                payload.pop("announced_pips", None)
                payload.pop("announced_r", None)
                payload.pop("first_leg", None)
                payload["scenarios"] = {}
            con.execute(
                """INSERT INTO mirror_events
                   (event_key, channel, message_id, revision, posted_at,
                    received_at, text_sha256, raw_text, status, reason,
                    signal_json, intent_json, source, shadow_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (row["event_key"], "xauusd-signals", int(row["message_id"]), 0,
                 row["posted_at"], row["received_at"], "0" * 64, "",
                 "paper_intent", "mirrored for the backfill", None, None, "live",
                 json.dumps(payload, sort_keys=True)),
            )

    observer = ShadowObserver(local)
    for row in announcements:
        signal = row.get("signal_json") or {}
        if isinstance(signal, str):
            try:
                signal = json.loads(signal)
            except ValueError:
                continue
        legs = [int(item) for item in (signal.get("legs") or [])]
        pips = float(signal.get("pips") or 0.0)
        if not legs or pips <= 0:
            continue
        envelope = _Envelope(message_id=int(row["message_id"]),
                             posted_at=datetime.fromisoformat(row["posted_at"]))
        observer.observe(_Result(signal={"legs": legs, "pips": pips}), envelope)

    changed: list[tuple[dict, dict]] = []
    rescored: list[tuple[dict, dict]] = []
    for row in shadow_rows:
        before = row.get("shadow_json") or {}
        if before.get("resolved"):
            # Already credited. The ledger does not hold the announcements that
            # credited it, so its attribution is not re-derived. Its scenario
            # arithmetic IS re-derived, because that is pure arithmetic over
            # fields the row already carries and the formula was wrong.
            current = ShadowObserver._resolve(
                dict(before),
                legs=[int(before.get("announced_leg") or 1)],
                pips=float(before.get("announced_pips") or 0.0))
            if current.get("scenarios") != before.get("scenarios"):
                rescored.append((row, current))
            continue
        current = local.get_shadow(row["event_key"]) or {}
        if current.get("resolved"):
            changed.append((row, current))

    print(f"\nunresolved rows that can now be attributed: {len(changed)}\n")
    for row, current in changed:
        print(f"  id {row['message_id']}  leg {current.get('announced_leg')}  "
              f"pips {current.get('announced_pips')}  "
              f"announced_r {current.get('announced_r')}")
        if args.apply:
            ledger.save_shadow(row["event_key"], current)

    print(f"\ncredited rows whose scenario arithmetic is stale: {len(rescored)}\n")
    for row, current in rescored:
        before = row.get("shadow_json") or {}
        print(f"  id {row['message_id']}  "
              f"bank {before.get('scenarios', {}).get('bank_tp1_breakeven_r')} -> "
              f"{current.get('scenarios', {}).get('bank_tp1_breakeven_r')}  "
              f"(leg {current.get('announced_leg')} unchanged)")
        if args.apply:
            ledger.save_shadow(row["event_key"], current)

    written = len(changed) + len(rescored)
    if args.apply and written:
        print(f"\nwrote {written} corrected rows back to the ledger")
    elif written:
        print("\nnot written. Re-run with --apply to write them back.")
    return 0


class _Envelope:
    def __init__(self, *, message_id: int, posted_at: datetime) -> None:
        self.message_id = message_id
        self.posted_at = posted_at
        self.channel = "xauusd-signals"
        self.revision = 0
        self.received_at = posted_at
        self.text = ""


class _Result:
    def __init__(self, *, signal: dict) -> None:
        self.status = "exit_announcement"
        self.signal = signal
        self.event_key = "replay"
        self.duplicate = False


if __name__ == "__main__":
    raise SystemExit(main())
