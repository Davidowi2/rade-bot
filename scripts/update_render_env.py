"""Set the Render service's mirror configuration, preserving its secrets.

``GET /env-vars`` then ``PUT`` the union, so a setting that is already correct
is left alone and a secret this script does not know about is never dropped.
Render's ``PUT`` replaces the whole set, which is why the read comes first.

Secret-shaped values are never printed: the report shows a key's name, whether
it changed, and its value only when the key is not credential-shaped.

    .venv/Scripts/python.exe scripts/update_render_env.py
    .venv/Scripts/python.exe scripts/update_render_env.py --dry-run
"""
from __future__ import annotations

import os
import sys

import requests
from dotenv import load_dotenv

load_dotenv(".env")

SERVICE = os.getenv("RADE_RENDER_SERVICE_ID", "srv-dbsaork9v7es73c6hheg")
API = "https://api.render.com/v1"

#: Keys whose value is a credential. Never printed, never invented.
SECRET_SHAPED = ("PASSWORD", "SECRET", "TOKEN", "KEY", "HASH", "SESSION",
                 "SERVICE_ROLE", "PRIVATE", "CREDENTIAL")

#: The mirror's own settings. Everything here is a fact about how the mirror
#: runs, not a credential. Values that must come from a human are absent and
#: are reported as missing rather than defaulted.
DESIRED: dict[str, str] = {
    # runtime
    "PYTHON_VERSION": "3.12.6",
    "PYTHONPATH": "src",
    # intake
    "MIRROR_CHANNEL": "@XAUUSD_FOREX4",
    "MIRROR_RUN_LISTENER": "1",
    "MIRROR_START_AT": "latest",
    "MIRROR_ALLOW_HISTORY_IMPORT": "0",
    "MIRROR_MAX_SIGNAL_AGE_S": "900",
    "MIRROR_CATCHUP_EVERY_S": "3",
    "MIRROR_RECONNECT_S": "900",
    "MIRROR_NOTIFY_RETRY_S": "300",
    "MIRROR_HEALTH_MAX_AGE_S": "90",
    "MIRROR_STATE": "/tmp/mirror_state.json",
    "MIRROR_HEARTBEAT": "/tmp/mirror_listener.heartbeat.json",
    "MIRROR_DUPLICATE_WINDOW_S": "900",
    # sizing. 100 units/lot is the broker's own lotSize for XAUUSD on the
    # destination account, read 2026-11-15. CONFIRMED=1 is what lets a signal
    # be sized at all; while it is 0 every market call is refused.
    #
    # Updated 2026-11-16: Raised ceiling to $30 (from $25) to allow 15-point
    # stops at 0.02 lots ($2.00/point). Channel posts 10-12 point stops, and
    # $30 ceiling still keeps 2 losses ($40) under the daily breaker ($48.63).
    "MIRROR_FIXED_LOTS": "0.02",
    "MIRROR_MAX_TRADE_RISK_USD": "30",
    "MIRROR_CONTRACT_UNITS_PER_LOT": "100",
    "MIRROR_CONTRACT_UNITS_CONFIRMED": "1",
    "MIRROR_EQUITY": "4862.73",
    # quotes: a NOW call cannot be priced without a provider
    "MIRROR_QUOTE_PROVIDER": "tradelocker",
    "MIRROR_QUOTE_MAX_AGE_S": "2",
    # execution: the destination is pinned to the demo host (BLBRY 2346225) and
    # the gateway refuses any other environment or account.
    #
    # MIRROR_EXECUTE is deliberately NOT in this table. Whether real orders are
    # placed is a decision, not a setting: a script whose whole job is "make the
    # configuration match" must not be able to switch trading on as a side
    # effect of being run, and must not be able to switch it off either. The
    # current value is reported at the top of the run and left untouched.
    "MIRROR_MANAGE_EVERY_S": "5",
    "MIRROR_FILL_TIMEOUT_S": "300",
    "MIRROR_STOP_WAIT_S": "600",
    # The entry gate: refuse a fill whose reward to the FINAL target is less
    # than 0.4x the risk from that fill. 0.4 is the break-even of the outcome
    # distribution under trail_to_target (0.513 * r3 - 0.206 = 0 at r3 = 0.40,
    # using the channel's measured 79.4 % TP1 reach rate). The old 0.9 belonged
    # to hold_to_final, which returned 0R on every call that reached TP1 and
    # pulled back. 0 switches it off.
    "MIRROR_MIN_ENTRY_R": "0.4",
    # The exit policy. Hold in full and ratchet the stop behind the best price
    # the trade has seen. One leg only - the final target, closed by the
    # broker's attached take profit.
    #
    # It replaced trail_to_target on 2026-12-12, which parked the stop at
    # breakeven from TP1 until TP2 and gave the whole gain back between them.
    # Over the 46 calls the shadow observer resolved to 2026-12-11, walked
    # through the broker's bars: trail_profit +0.100R mean / +0.205R median /
    # 80% profitable, against trail_to_target +0.095R / +0.000R / 28%.
    # Re-derive with scripts/measure_trailing_stops.py.
    "MIRROR_EXIT_POLICY": "trail_profit",
    "MIRROR_TRAIL_ENGAGE_R": "0.3",
    "MIRROR_TRAIL_DISTANCE_R": "0.3",
    # pre-trade risk controls
    "MIRROR_MAX_OPEN_POSITIONS": "1",
    "MIRROR_DAILY_LOSS_FRACTION": "0.01",
    # A fixed dollar ceiling on the day's loss, applied alongside the fraction.
    # Whichever gives the HIGHER floor wins, so this can only tighten the
    # breaker. Needed because the fraction scales with the account: 1% of the
    # 100,995 Plexy demo balance is 1,010, which is not a risk limit anyone
    # meant to set. At 0.02 lots a full stop is about 30, so 150 is five
    # losing trades.
    "MIRROR_MAX_DAILY_LOSS_USD": "150",
    "MIRROR_MAX_DRAWDOWN_FRACTION": "0.0335",
    "MIRROR_MAX_SPREAD": "1.0",
    # Slippage, measured as movement AGAINST us from the published entry only.
    #
    # The points ceiling stays off. Measured over the 13 fills on the ledger
    # (2026-12-08) the drift is 0.20-9.44 points with a median of 6.60 - a
    # 2.0-point cap would refuse 10 of 13 and a 10.0-point cap would refuse
    # none, so the unit cannot separate a bad entry from an ordinary one.
    "MIRROR_MAX_SLIPPAGE": "0",
    # The ratio can. Drift as a multiple of the published stop distance is
    # 0.02-0.94 for eleven of those fills, 1.16 for one, and 2.32 for
    # RADE-2dfcba89 - the trade that filled 9.27 points past a 4-point stop and
    # lost 26.92 on a call sized for 8.00. At 1.0 the market may not already
    # have moved further against us than the entire stop.
    "MIRROR_MAX_SLIPPAGE_R": "1.0",
}


#: The one setting this script reads but never writes. Whether real orders are
#: placed must be a deliberate act, so it is reported and preserved.
TRADING_SWITCH = "MIRROR_EXECUTE"


def is_secret(name: str) -> bool:
    return any(part in name.upper() for part in SECRET_SHAPED)


def current_env(headers: dict) -> dict[str, str]:
    """Every env var, following Render's cursor pagination.

    The endpoint returns 20 rows per page. Reading only the first page and
    writing the union back would silently delete everything past it.
    """
    out: dict[str, str] = {}
    cursor: str | None = None
    for _ in range(20):
        params = {"cursor": cursor} if cursor else {}
        r = requests.get(f"{API}/services/{SERVICE}/env-vars", headers=headers,
                         params=params, timeout=30)
        r.raise_for_status()
        batch = r.json()
        if not isinstance(batch, list) or not batch:
            break
        for item in batch:
            env_var = item.get("envVar") or {}
            out[env_var.get("key", "")] = env_var.get("value") or ""
        cursor = batch[-1].get("cursor") or None
        if not cursor:
            break
    return out


def main() -> int:
    dry = "--dry-run" in sys.argv
    token = (os.getenv("RENDER_API_KEY") or "").strip()
    if not token:
        print("RENDER_API_KEY is not set")
        return 2
    headers = {"Authorization": f"Bearer {token}",
               "Accept": "application/json",
               "Content-Type": "application/json"}

    before = current_env(headers)
    after = dict(before)
    after.update(DESIRED)

    print(f"service {SERVICE}: {len(before)} vars present, "
          f"{len(DESIRED)} mirror settings declared\n")

    switch = (before.get(TRADING_SWITCH) or "").strip()
    if switch == "1":
        print(f"{TRADING_SWITCH}=1  REAL ORDERS ARE BEING PLACED")
        print("  This run will not change it. To stop trading, set it to 0 in "
              "the Render dashboard.")
    elif switch == "0":
        print(f"{TRADING_SWITCH}=0  paper mode; no orders are placed")
    else:
        print(f"{TRADING_SWITCH} is unset  paper mode; no orders are placed")
    print("  (this script never writes that value)\n")

    print(f"{'KEY':<40} {'STATE':<10} VALUE")
    print("-" * 96)
    changed = 0
    for key in sorted(after):
        old = before.get(key)
        new = after[key]
        if old is None:
            state = "ADDED"
        elif old != new:
            state = "CHANGED"
        else:
            state = "same"
        if state != "same":
            changed += 1
        shown = "***" if is_secret(key) else (new or "(empty)")
        if not is_secret(key) and len(shown) > 44:
            shown = shown[:41] + "..."
        print(f"{key:<40} {state:<10} {shown}")

    missing = sorted(k for k in DESIRED if not after.get(k))
    if missing:
        print(f"\ndeclared but empty: {', '.join(missing)}")

    if dry:
        print("\n--dry-run: nothing written")
        return 0

    payload = [{"key": k, "value": v} for k, v in after.items() if v != ""]
    r = requests.put(f"{API}/services/{SERVICE}/env-vars", headers=headers,
                     json=payload, timeout=60)
    print(f"\nPUT -> {r.status_code} ({len(payload)} vars)")
    if r.status_code >= 400:
        print(r.text[:500])
        return 1
    print(f"{changed} setting(s) changed; {len(payload) - changed} unchanged")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
