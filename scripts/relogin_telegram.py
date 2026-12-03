"""Replace the Telegram session, without ever printing it.

The existing session was invalidated on 2026-12-03 by an
``AuthKeyDuplicatedError``: the same key was used from two addresses at once
(the deployed listener and a local analysis run). Telegram revokes the key, so
the deployed service keeps working on its open connection and then cannot log
in again after a restart.

Three steps, because the code arrives on the operator's phone:

    python scripts/relogin_telegram.py send --phone +4915...
    python scripts/relogin_telegram.py verify --code 12345
    python scripts/relogin_telegram.py push

``send`` writes a fresh session file and asks Telegram for a code. ``verify``
completes the login and stores the string session in a local file that is not
printed. ``push`` copies it to the Render environment variable and deletes the
file. Nothing sensitive is written to stdout at any point.

Add ``--password`` to ``verify`` if the account has two-step verification.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

SESSION_FILE = ROOT / "relogin_session"
STORE = ROOT / ".relogin_session.txt"
STATE = ROOT / ".relogin_state.json"
RENDER_SERVICE = "srv-dbsaork9v7es73c6hheg"


def _client():
    from telethon import TelegramClient

    api_id = int(os.getenv("TELEGRAM_API_ID", "0"))
    api_hash = os.getenv("TELEGRAM_API_HASH", "")
    if not api_id or not api_hash:
        raise SystemExit("TELEGRAM_API_ID / TELEGRAM_API_HASH are not set in .env")
    return TelegramClient(str(SESSION_FILE), api_id, api_hash)


def send(phone: str) -> int:
    import asyncio

    async def run() -> None:
        client = _client()
        await client.connect()
        sent = await client.send_code_request(phone)
        # The hash lives in memory on the client, so a separate `verify`
        # process cannot see it. Persist it next to the session file.
        STATE.write_text(json.dumps({
            "phone": phone, "phone_code_hash": sent.phone_code_hash}),
            encoding="utf-8")
        print(f"code sent to {phone} via {sent.type.__class__.__name__}")
        await client.disconnect()

    asyncio.run(run())
    print("now run: verify --code <the code you received>")
    return 0


def verify(code: str, password: str | None) -> int:
    import asyncio

    from telethon.errors import SessionPasswordNeededError
    from telethon.sessions import StringSession

    if not STATE.exists():
        raise SystemExit("no pending login: run send --phone <number> first")
    state = json.loads(STATE.read_text(encoding="utf-8"))
    phone = state["phone"]
    phone_code_hash = state["phone_code_hash"]

    async def run() -> str:
        client = _client()
        await client.connect()
        try:
            try:
                await client.sign_in(phone=phone, code=code,
                                     phone_code_hash=phone_code_hash)
            except SessionPasswordNeededError:
                if not password:
                    raise SystemExit("two-step verification is on: pass --password")
                await client.sign_in(password=password)
            me = await client.get_me()
            print(f"signed in as {getattr(me, 'username', None) or me.id}")
            # Build the string session from the live session, before the
            # client closes and before anything is written to disk.
            return StringSession.save(client.session)
        finally:
            await client.disconnect()

    string = asyncio.run(run())
    if not string:
        raise SystemExit("the login did not produce a session key")
    STORE.write_text(string, encoding="utf-8")
    print(f"session stored locally ({len(string)} chars); run: push")
    return 0


def push() -> int:
    key = os.getenv("RENDER_API_KEY", "")
    if not key:
        raise SystemExit("RENDER_API_KEY is not set in .env")
    if not STORE.exists():
        raise SystemExit("no stored session: run verify first")
    secret = STORE.read_text(encoding="utf-8").strip()

    base = f"https://api.render.com/v1/services/{RENDER_SERVICE}/env-vars"

    def call(method: str, url: str, payload=None):
        data = json.dumps(payload).encode() if payload is not None else None
        request = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": f"Bearer {key}", "Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=60) as response:
            body = response.read()
            return response.status, (json.loads(body) if body else None)

    _, current = call("GET", base + "?limit=100")
    pairs = [{"key": item["envVar"]["key"], "value": item["envVar"]["value"]}
             for item in current]
    replaced = False
    for pair in pairs:
        if pair["key"] == "TELEGRAM_SESSION":
            pair["value"] = secret
            replaced = True
    if not replaced:
        pairs.append({"key": "TELEGRAM_SESSION", "value": secret})

    status, _ = call("PUT", base, pairs)
    print(f"env updated: {len(pairs)} vars, TELEGRAM_SESSION {'replaced' if replaced else 'added'} (HTTP {status})")

    STORE.unlink(missing_ok=True)
    # Telethon appends ".session" to the name it is given, so the credential on
    # disk is relogin_session.session - not relogin_session. Removing only the
    # latter leaves a live auth key behind, and any local script that opened it
    # would log in with the deployed service's key and get it revoked again.
    for path in (SESSION_FILE, SESSION_FILE.with_suffix(".session"), STATE):
        path.unlink(missing_ok=True)
    print("local session files removed. A deploy is needed to pick the change up.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p_send = sub.add_parser("send")
    p_send.add_argument("--phone", required=True)
    p_verify = sub.add_parser("verify")
    p_verify.add_argument("--code", required=True)
    p_verify.add_argument("--password", default=None)
    sub.add_parser("push")
    args = parser.parse_args()

    if args.command == "send":
        return send(args.phone)
    if args.command == "verify":
        return verify(args.code, args.password)
    return push()


if __name__ == "__main__":
    raise SystemExit(main())
