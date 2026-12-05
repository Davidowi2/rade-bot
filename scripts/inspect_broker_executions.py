"""Pull the broker's own execution record for the two suspect positions.

Read-only: it logs in, reads executions, and prints. No order is placed and no
position is touched.

    python scripts/inspect_broker_executions.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

from rade.execution.gateway import tradelocker_gateway_from_env  # noqa: E402

POSITIONS = {360287970195208386: "19592", 360287970195223919: "19617"}


def main() -> int:
    gateway = tradelocker_gateway_from_env()
    print("account:", gateway.account_state())
    print("equity:", gateway.equity())
    frame = gateway.client.get_all_executions()
    print("execution frame:", type(frame).__name__, getattr(frame, "shape", ""))
    try:
        text = frame.to_string()
    except Exception:
        text = str(frame)
    for line in text.splitlines():
        if any(str(pid) in line for pid in POSITIONS):
            print(line)
    print("--- full frame (last 25 rows) ---")
    print("\n".join(text.splitlines()[-25:]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
