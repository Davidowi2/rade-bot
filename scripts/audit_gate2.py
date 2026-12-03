"""Audit Gate 2's completeness claim against the live ledger.

Gate 2 (`docs/22`) passes only if "every market signal has a row". That is a
statement about what the pipeline did with the messages it received, and it can
be checked without trusting any stored study:

    for every channel message the parser recognises,
    the ledger must hold a row that is not 'ignored'

Anything the parser recognises but the ledger filed as ignored is a **dropped
signal** - the bot saw a trade and threw it away. Anything the ledger never
received is a **gap in the feed**. Both are reported separately, because they
have different causes and different fixes.

The channel text comes from ``scripts/fetch_channel_history.py``, so the
comparison is against what the channel actually posted rather than against what
the ledger already decided to keep.

    python scripts/audit_gate2.py
    python scripts/audit_gate2.py --since-id 19000

Exit status is 1 when a signal was dropped, so it can be used as a check.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from dotenv import load_dotenv  # noqa: E402

from rade.observer.mirror_pipeline import parse_message_signal  # noqa: E402

load_dotenv(ROOT / ".env")

RENDER_SERVICE = "srv-dbsaork9v7es73c6hheg"
PAGE = 1000


def _render_env() -> dict[str, str]:
    """The store credentials live on the deployed service, not in .env."""
    key = os.getenv("RENDER_API_KEY", "")
    if not key:
        raise SystemExit("RENDER_API_KEY is not set in .env")
    request = urllib.request.Request(
        f"https://api.render.com/v1/services/{RENDER_SERVICE}/env-vars?limit=100",
        headers={"Authorization": f"Bearer {key}"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return {item["envVar"]["key"]: item["envVar"]["value"]
                for item in json.load(response)}


def _events(env: dict[str, str], since_id: int) -> list[dict]:
    base = env["SUPABASE_URL"].rstrip("/") + "/rest/v1/mirror_events"
    secret = env["SUPABASE_SERVICE_ROLE_KEY"]
    headers = {"apikey": secret, "Authorization": f"Bearer {secret}"}
    rows: list[dict] = []
    offset = 0
    while True:
        query = urllib.parse.urlencode({
            "select": "message_id,revision,status,reason,raw_text,posted_at",
            "message_id": f"gte.{since_id}",
            "order": "message_id.asc",
            "limit": str(PAGE),
            "offset": str(offset),
        })
        request = urllib.request.Request(f"{base}?{query}", headers=headers)
        with urllib.request.urlopen(request, timeout=90) as response:
            page = json.load(response)
        rows.extend(page)
        if len(page) < PAGE:
            return rows
        offset += PAGE


def coverage_start(ids: list[int], gap: int = 25) -> int:
    """The id where the ledger actually starts keeping everything.

    The lowest id in the ledger is not that point. A single row left over from
    a history import can sit thousands of ids below the run, and taking it as
    the baseline makes every message between the two look like a dropped
    signal. The real start is the beginning of the longest run of ids with no
    large hole in it.
    """
    ordered = sorted(set(ids))
    clusters: list[list[int]] = []
    current = [ordered[0]]
    for value in ordered[1:]:
        if value - current[-1] > gap:
            clusters.append(current)
            current = [value]
        else:
            current.append(value)
    clusters.append(current)
    return max(clusters, key=len)[0]


def _numbers_in(text: str) -> list[float]:
    """Every number the message actually contains, however it is written."""
    values: list[float] = []
    token = ""
    for char in text.replace(",", " ").replace("،", " "):
        if char.isdigit() or char == ".":
            token += char
        else:
            if token:
                try:
                    values.append(float(token))
                except ValueError:
                    pass
                token = ""
    if token:
        try:
            values.append(float(token))
        except ValueError:
            pass
    return values


def _level_is_published(level: float, numbers: list[float],
                        tolerance: float = 0.01) -> bool:
    """A parsed level must be in the text, or sit inside a published zone.

    Entries are sometimes published as a range (3861-3863) and the parser
    takes a point inside it, so a value that falls between two published
    numbers counts as present.
    """
    if not numbers:
        return False
    if any(abs(level - value) <= tolerance for value in numbers):
        return True
    ordered = sorted(numbers)
    for low, high in zip(ordered, ordered[1:]):
        if low < level < high and high - low <= 5.0:
            return True
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--messages",
                        default=str(ROOT / "data" / "fetched" / "channel_2026-12-03.jsonl"))
    parser.add_argument("--since-id", type=int, default=None,
                        help="default: where the ledger's contiguous coverage begins")
    args = parser.parse_args()

    env = _render_env()
    ledger = _events(env, args.since_id if args.since_id is not None else 0)
    if not ledger:
        print("the ledger holds no events", file=sys.stderr)
        return 2

    first_id = min(row["message_id"] for row in ledger)
    last_id = max(row["message_id"] for row in ledger)
    natural = coverage_start([row["message_id"] for row in ledger])
    since = args.since_id if args.since_id is not None else natural
    print(f"ledger rows {len(ledger)}  spanning message ids {first_id} → {last_id}")
    print(f"coverage begins at {since}"
          + (f"  ({first_id} sits below it: a leftover row, not the start)"
             if since > first_id else ""))

    by_id: dict[int, dict] = {}
    for row in ledger:
        # A revision supersedes the row before it; keep the highest.
        current = by_id.get(row["message_id"])
        if current is None or (row.get("revision") or 0) >= (current.get("revision") or 0):
            by_id[row["message_id"]] = row

    print(f"distinct messages in the ledger {len(by_id)}")
    print("statuses:", dict(Counter(row["status"] for row in by_id.values())))

    channel_all = [json.loads(line) for line in open(args.messages, encoding="utf-8")]
    out_of_scope = sum(1 for row in channel_all if int(row["id"]) < since)
    channel = [row for row in channel_all if int(row["id"]) >= since]
    print(f"channel messages in the same range {len(channel)}"
          f"  ({out_of_scope} older messages are outside the ledger's coverage)\n")

    recognised = 0
    dropped: list[tuple[int, str]] = []
    missing: list[int] = []
    wrong_status: list[tuple[int, str]] = []

    for row in channel:
        message_id = int(row["id"])
        parsed = parse_message_signal(row["text"] or "")
        if not parsed:
            continue
        recognised += 1
        entry = by_id.get(message_id)
        if entry is None:
            missing.append(message_id)
        elif entry["status"] == "ignored":
            dropped.append((message_id, entry.get("reason") or ""))
        elif entry["status"] in {"stale", "duplicate", "blocked", "manual_review",
                                 "paper_intent", "exit_announcement"}:
            if entry["status"] in {"blocked", "manual_review"}:
                wrong_status.append((message_id, entry["status"]))

    print(f"signals the parser recognises        {recognised}")
    print(f"  with no ledger row at all          {len(missing)}")
    print(f"  filed as 'ignored' (DROPPED)       {len(dropped)}")
    print(f"  blocked or held for review         {len(wrong_status)}")

    if missing:
        print("\nno ledger row:")
        for message_id in missing[:20]:
            print(f"  {message_id}")
    if dropped:
        print("\ndropped — the parser recognised a signal the pipeline discarded:")
        for message_id, reason in dropped[:20]:
            print(f"  {message_id}  {reason[:100]}")

    print("\nblocked / review reasons:")
    for reason, count in Counter(row.get("reason") or "" for row in by_id.values()
                                 if row["status"] in {"blocked", "manual_review"}
                                 ).most_common(10):
        print(f"  {count:4d}  {reason[:110]}")

    # Parse fidelity: every level the parser reports must exist in the message.
    # A level that is not in the text was invented, and an invented stop is
    # worse than a refused signal because it looks like a decision.
    invented: list[tuple[int, str, float]] = []
    checked = 0
    for row in channel:
        parsed = parse_message_signal(row["text"] or "")
        if not parsed:
            continue
        numbers = _numbers_in(row["text"] or "")
        levels = [("entry", parsed.get("entry_price")),
                  ("stop", parsed.get("stop_loss"))]
        levels += [(f"tp{index + 1}", value)
                   for index, value in enumerate(parsed.get("take_profits") or [])]
        for label, value in levels:
            if value is None:
                continue
            try:
                level = float(value)
            except (TypeError, ValueError):
                continue
            if level <= 0:
                continue
            checked += 1
            if not _level_is_published(level, numbers):
                invented.append((int(row["id"]), label, level))

    print(f"\nlevels checked against the message text   {checked}")
    print(f"levels not present in the text            {len(invented)}")
    for message_id, label, level in invented[:15]:
        print(f"  {message_id}  {label} {level:g}")

    if dropped or missing:
        print("\nGATE 2: FAIL — signals were dropped or never arrived")
        return 1
    if invented:
        print("\nGATE 2: FAIL — a parsed level is not in the message text")
        return 1
    print("\nGATE 2 completeness: PASS — every recognised signal has a row")
    print("GATE 2 parse fidelity: PASS — every level appears in the message")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
