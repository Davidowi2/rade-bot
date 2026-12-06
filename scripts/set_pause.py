"""Throw or clear the execution pause switch, through the real ledger code.

The switch is one row in ``mirror_control`` and the deployed process reads it
before every order, so this takes effect without a restart. It goes through
``SupabaseLedger.set_paused`` rather than a hand-written PATCH so there is one
implementation of the switch and the operator cannot set a shape the engine
does not read.

It reads the credentials from the *deployed* service, not from ``.env``: the
local file points at a different broker account (D8 in docs/35), and a switch
written to a different project would report success while changing nothing.

    python scripts/set_pause.py --state                     # read it
    python scripts/set_pause.py --resume --reason "why"
    python scripts/set_pause.py --pause  --reason "why"
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rade.observer.store import RequestsTransport, SupabaseLedger  # noqa: E402

SERVICE = "srv-dbsaork9v7es73c6hheg"


def load_env(path: Path = ROOT / ".env") -> dict[str, str]:
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        key, value = s.split("=", 1)
        out[key.strip()] = value.strip().strip('"').strip("'")
    return out


def deployed_env() -> dict[str, str]:
    token = load_env().get("RENDER_API_KEY", "")
    if not token:
        raise SystemExit("RENDER_API_KEY is not in .env")
    request = urllib.request.Request(
        f"https://api.render.com/v1/services/{SERVICE}/env-vars?limit=100",
        headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(request, timeout=60) as response:
        body = json.load(response)
    return {item["envVar"]["key"]: item["envVar"]["value"] for item in body}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--state", action="store_true", help="print the switch")
    group.add_argument("--resume", action="store_true", help="clear the switch")
    group.add_argument("--pause", action="store_true", help="throw the switch")
    parser.add_argument("--reason", default="", help="why, in one line")
    parser.add_argument("--by", default="operator", help="who")
    args = parser.parse_args()

    env = deployed_env()
    ledger = SupabaseLedger(RequestsTransport(env["SUPABASE_URL"],
                                              env["SUPABASE_SERVICE_ROLE_KEY"]))

    before = ledger.control()
    print(f"before: {before}")

    if args.state:
        return 0
    if not args.reason.strip():
        raise SystemExit("--reason is required when changing the switch")

    after = ledger.set_paused(paused=bool(args.pause), reason=args.reason,
                              changed_by=args.by)
    print(f"wrote : {after}")
    print(f"read  : {ledger.control()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
