"""Fetch the channel's messages directly from Telegram.

The archived cohort and the replay inputs are not used for anything here. They
are treated as unreliable: several conclusions drawn from them were later
withdrawn, and a decision about exits has to rest on what the channel actually
posted.

Read-only. It opens the user session, walks the history, writes JSONL, and
exits. Nothing is sent anywhere and no broker is touched.

    python scripts/fetch_channel_history.py
    python scripts/fetch_channel_history.py --limit 500
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")


async def _run(out: Path, limit: int | None) -> int:
    from rade.ingestion.telegram.client import make_client

    client = make_client()
    await client.connect()
    if not await client.is_user_authorized():
        print("the Telegram session is not authorised", file=sys.stderr)
        await client.disconnect()
        return 2

    entity = await client.get_entity(os.getenv("TELEGRAM_CHANNEL", ""))
    print(f"channel: {getattr(entity, 'title', entity)}")

    out.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    with out.open("w", encoding="utf-8") as handle:
        async for message in client.iter_messages(entity, limit=limit):
            text = message.message or ""
            if not text.strip():
                continue
            handle.write(json.dumps({
                "id": int(message.id),
                "date": message.date.astimezone(timezone.utc).isoformat(),
                "text": text,
            }, ensure_ascii=False) + "\n")
            written += 1
            if written % 500 == 0:
                print(f"  {written} messages…", flush=True)

    await client.disconnect()
    print(f"wrote {written} messages to {out}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default=str(ROOT / "data" / "fetched" / "channel.jsonl"))
    parser.add_argument("--limit", type=int, default=None)
    args = parser.parse_args()
    return asyncio.run(_run(Path(args.out), args.limit))


if __name__ == "__main__":
    raise SystemExit(main())
