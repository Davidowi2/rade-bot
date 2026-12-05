# The two bad trades, and the patches that did not hold

Written 2026-12-05 from the live ledger, the broker's own account list, and the
service's own log. No archived cohort and no replay output was used: every
number below was pulled at the time of writing.

## The two trades

Both are the most recent fills the mirror ever made. Both were calls that
reached TP3 in the trader's channel.

| | `19592` | `19617` |
|---|---|---|
| posted (UTC) | 2026-12-03 00:32:42 | 2026-12-03 09:31:26 |
| call | BUY 3642, SL 3632, TP 3650/3655/3660 | BUY 3655, SL 3645, TP 3661/3665/3670 |
| channel lag | 6.3 s | 15.8 s |
| our fill | **3649.9** (+7.9) | **3662.91** (+7.91) |
| fill vs TP1 | 0.1 *below* TP1 | **1.91 past TP1** |
| stop attached | 3632 | 3645 |
| closed (UTC) | 00:54:34 | 09:33:04 |
| closed at | not recorded | 3662.77 |
| result | ≈ −$4.84 | −$0.14 |
| trader's call | TP2 01:56, TP3 01:58 | TP3 09:37 |

The trader was right twice. The copier lost twice.

The exact close price of `19592` is not recoverable: its order-history read
returned nothing usable at 00:54 and the ledger recorded no close price. The
equity delta between the two surrounding risk snapshots (4882.29 → 4877.45)
puts the loss at **−$4.84**. `19617` closed at 3662.77 from a fill of 3662.91,
which is **−$0.14**.

### Cause 1 — the call is already at its first target when it is posted

The channel posted the call and its first target **in the same second**:

```
[19592] 00:32:42  XAUUSD BUY NOW 3642✅ | Sl : 3632 | Tp : 3650 | Tp : 3655 | Tp : 3660
[19594] 00:32:42  Tp 1 hit, +80 pip ❤️‍🔥✈
```

```
[19617] 09:31:26  XAUUSD BUY NOW 3655✅ | Sl : 3645 | Tp : 3661 | Tp : 3665 | Tp : 3670
[19619] 09:31:26  Tp 1 hit, +60 pip ❤️‍🔥✈
[19622] 09:31:26  Tp 2 hit, +110 pip ❤️‍🔥✈
```

So the published entry price is history before the message is readable. The
copier then buys at the top of the move: 7.9 points above the stated entry in
both cases. The stop is still the trader's, so the real risk becomes 17.9
points instead of 10 — 1.8× what the call intended — while the remaining
distance to TP3 is 5 to 10 points.

Across the ledger's 55 signals, **21.8 % had their first target announced in
the same second as the call**. This is a property of the channel, not a bug in
the copier, and no amount of latency tuning fixes it: the message is written
after the move.

### Cause 2 — a stop armed inside the spread is not a stop

`19617` filled at 3662.91 with TP1 at 3661. The ladder saw TP1 already passed
and tried to move the stop to 3661. That level is behind the fill, so
`_repair_losing_stop` (added in `d38af74`, "Fix the exit that kills trades in
minutes") stepped in and armed **breakeven — the fill itself, 3662.91** — while
the bid was 3662.95.

For a long the position is marked at the bid, so a stop four hundredths below
the mark is not protection. It was taken out at **3662.77 seventy seconds after
entry**, and the call then ran to TP3.

The guard `stop_move_is_risk_reducing` only asks whether the level is on the
right side of the market. It does not ask whether it is far enough away to be a
stop rather than a market exit. A spread is the distance the market moves
against a position the instant it opens; a stop closer than that cannot survive
the next tick.

### Cause 3 — a modification that failed, and applied anyway

The service log at 09:31:55 — one second after the stop move:

```
[ERROR tradelocker_api._raise_from_response_status]: Received response:
  <title>Access denied | demo.tradelocker.com used Cloudflare to restrict access</title>
  You are being rate limited        (Cloudflare 1015)
```

The broker answered the stop modification with an HTML error page. The SDK
reported failure, and the engine recorded:

```
tp1  stop_deferred  attempt 1: the broker refused the breakeven stop at 3662.91
```

The position was then closed **on that very stop**. A stop at 3645 cannot fill
at 3662.77 — a sell stop below the market only fills at or below its level — so
the only stop that could have filled there is the breakeven level we asked for.
The modification had been applied; the refusal was a misread response.

That is the worst combination available: the manager believes it has no stop
where it has one, and stops managing a position it is still exposed to.

### Cause 4 — the intake had been dead for seventeen hours

Separate from the trades, and found while checking them. `/api/status`:

```
"thread_alive": true,
"beat_at": "2026-12-04T17:23:52Z",
"heartbeat_age_s": 61415,
"healthy": false
```

The listener logged `reconnecting` at 17:23:54, the server closed the connection
at 17:25:24, and the thread sat inside that await until this investigation. The
process kept answering `/livez` 200 the whole time, so Render never replaced it.

Two things allowed it:

* **Telethon has no deadline.** `connect`, `get_entity` and a history fetch can
  pend for ever on a half-open socket. Nothing raises, so nothing retries.
* **No supervisor.** `start_listener_thread` ran one thread and returned. A
  thread that wedges is `is_alive() == True`, so even a liveness check would
  have passed.

Moving `healthCheckPath` to `/livez` in `b2f1e01` was right — it stopped a
revoked Telegram key from blocking deploys — but it removed the only mechanism
that used to restart a dead intake, and nothing replaced it. That is the patch
that did not hold.

### Cause 5 — a wrong turn worth recording: the local credentials are not the deployment's

While checking the trades I read the broker from a local script and found two
accounts — $30.16 and $100,995.55 — neither holding the bot's orders. The
obvious reading was that the mirror's account had been removed, and this
document said so for a while.

It was wrong. The local `.env` and the deployment do not use the same broker
login: the account id is `2509174` locally and `2346225` on Render, and the
passwords differ. The two lists were never the same list.

The deployment's own boot line on the redeploy settles it:

```
pre-trade state readable: equity 4877.24; ...
sizing equity from the broker at startup: 4877.24
```

The account is alive, unchanged, and carries the same balance it had on
2026-12-03. Nothing about the destination was broken.

This is recorded because it nearly produced a confident, wrong conclusion, and
because a local script that placed orders would have hit a different account
than the bot. Local broker reads are not evidence about the live account unless
the credentials are known to match.

## What changed

**Intake (`src/rade/observer/listener.py`, `service.py`)**

* Every Telegram call runs under a deadline (`MIRROR_RPC_TIMEOUT_S`, default
  90 s). A fetch is bounded per message, not per batch, so a long backlog still
  completes while a silent socket raises.
* `ListenerSupervisor` replaces the bare thread. It watches the **heartbeat**,
  not `is_alive()`, because a wedged thread reports itself alive. A stale beat
  (`MIRROR_LISTENER_STALE_S`, default 180 s) or an exited thread starts a
  replacement. Restarts are safe: the cursor is persisted and the ledger
  suppresses duplicates.
* `is_alive()` on the supervisor reports the worker, so monitoring stays honest.

**Stop management (`src/rade/execution/engine.py`)**

* A stop is never armed closer to the market than one spread (or one tick,
  whichever is larger). If there is no room the move **waits** — recorded once
  as `stop_waiting`, not counted as a failed attempt — and is applied on the
  first pass with room.
* The broker's attached levels decide whether a modification took effect, not
  the call's boolean. The position is re-read before any conclusion, so a
  rate-limited response can no longer be recorded as a refusal.

**Account pin (`src/rade/execution/gateway.py`)** — not changed. The concern
that prompted it (Cause 5) was a misreading; `TLAPI` already refuses to
construct with an account id the login does not hold, so there was no silent
fallback to fix.

**Tests** — 718 passing, 9 new. Each new test was checked against the old code
and fails there:

| test | old behaviour |
|---|---|
| `test_breakeven_is_not_armed_inside_the_spread` | arms the stop 5 ticks from the mark |
| `test_the_wait_ends_when_the_market_makes_room` | arms it on the first pass |
| `test_a_modification_that_reports_failure_but_applied_is_recorded` | logs a refusal and loses track of the stop |
| `test_waiting_is_not_reported_as_a_stop_that_moved` | advances the ladder, sends a false "stop moved" |
| `test_a_refused_stop_says_so_instead_of_claiming_a_move` | sends "[TP1 PASSED]" about a stop that never moved |
| `test_a_fetch_that_never_answers_is_abandoned` | hangs |
| `test_a_connect_that_never_answers_is_abandoned` | hangs |
| `test_the_supervisor_replaces_a_wedged_intake` | no supervisor exists |
| `test_the_supervisor_replaces_a_thread_that_exited` | no supervisor exists |

## Not fixed, and needs a decision

1. **Should a call whose first target has already printed be taken at all?**
   Measured: 21.8 % of calls. The copier enters those at or past TP1, with the
   trader's full stop and almost no room to TP3. The ledger sample (55 signals,
   truncated exit history) is too small to say whether skipping them is better
   than re-planning them, and neither should be chosen on a guess. The honest
   next step is to record, at entry, whether TP1 had already been reached, and
   decide from a few weeks of that.

2. **Broker rate limiting.** The Cloudflare 1015 at 09:31:55 is not a one-off:
   the manager reads positions, quotes and orders on a 5-second loop. That is
   the traffic that earned the ban, and the ban is what corrupted the stop
   bookkeeping. Reducing the management cadence, or reusing one quote per pass,
   is worth measuring before the bot is left running unattended.

3. **The local `.env` points at a different broker account than the deployment**
   (`2509174` / `2346225`, different passwords). Read-only investigation is
   unaffected, but any local script that places or modifies orders would act on
   a different account from the bot. Either align the file or keep the two
   explicitly separate.

## What the fix does not do

It does not make a late entry good. If the market is already past TP1 when the
call arrives, waiting for a spread of room only changes *how* the trade ends,
not whether it should have been opened. That is item 1 above.

