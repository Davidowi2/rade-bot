"""Print the weekly shadow-mode decision. Read-only; never touches the broker.

Run this after a week of the listener running with MIRROR_SHADOW=1. It reads the
shadow records stored on mirror events and prints both the measured numbers and
the verdict from the rule that was agreed before the measurement started.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rade.observer.shadow import shadow_summary  # noqa: E402
from rade.observer.store import make_ledger  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=float, default=7.0)
    args = parser.parse_args()

    end = datetime.now(timezone.utc)
    start = end - timedelta(days=args.days)
    summary = shadow_summary(make_ledger(), days=int(args.days), now=end)
    summary["window"] = {"from": start.isoformat(), "to": end.isoformat()}
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0 if summary.get("readable") else 3


if __name__ == "__main__":
    raise SystemExit(main())
