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

### Cause 5 — the account pin no longer resolves

`/api/status` reports `account_number: 1`, `instrument_id: 4231`,
`route 2019639`. A fresh login today resolves to a **different account**:

| account id | accNum | balance | last order in history |
|---|---|---|---|
| 2452904 | 1 | **$30.16** | 2026-11-04 |
| 2509174 | 2 | **$100,995.55** | 2026-11-16 |

Neither holds a single order between 2026-11-25 and 2026-12-05, and neither
carries instrument 4231. The account the mirror traded (configured id
`2346225`, equity $4,877.45 on 2026-12-03) is **no longer on this login**.

`_resolve_account_number` compares the configured id against the broker's list
and, when nothing matches, falls through to the SDK's default. That fallback is
silent. It is why a fresh login now lands on account 2 while the running
process still holds account 1 — and it means the next deploy would have started
trading a $100k account with nobody having chosen it.

The exact close price of `19592` is not recoverable: its order-history read
failed at 00:54, and the account that held it is gone. The equity delta between
the two surrounding risk snapshots (4882.29 → 4877.45) puts the loss at
**−$4.84**.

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

**Account pin (`src/rade/execution/gateway.py`)**

* A configured account id that matches nothing makes the specification
  unverified, naming both the missing pin and the ids the broker offers. The
  executor already refuses to start on an unverified specification, so a
  removed account stops the copier instead of silently redirecting it.

**Tests** — 720 passing, 11 new. Each new test was checked against the old code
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
| `test_a_pin_that_matches_no_account_stops_the_executor` | falls back to the SDK default |
| `test_a_matching_pin_is_honoured` | (control) |

## Not fixed, and needs a decision

1. **Which account should the copier trade?** `2346225` is gone. The two
   remaining accounts differ by a factor of 3,300 in balance, and the drawdown
   and daily-loss floors are fractions of equity, so the choice changes the risk
   limits by the same factor. This has to be a human decision, and
   `TRADELOCKER_ACCOUNT_ID` and `MIRROR_DESTINATION_ACCOUNT_ID` both have to be
   updated to match before the bot is resumed.

2. **Should a call whose first target has already printed be taken at all?**
   Measured: 21.8 % of calls. The copier enters those at or past TP1, with the
   trader's full stop and almost no room to TP3. The ledger sample (55 signals,
   truncated exit history) is too small to say whether skipping them is better
   than re-planning them, and neither should be chosen on a guess. The honest
   next step is to record, at entry, whether TP1 had already been reached, and
   decide from a few weeks of that.

3. **Broker rate limiting.** The Cloudflare 1015 at 09:31:55 is not a one-off:
   the manager reads positions, quotes and orders on a 5-second loop. That is
   the traffic that earned the ban, and the ban is what corrupted the stop
   bookkeeping. Reducing the management cadence, or reusing one quote per pass,
   is worth measuring before the bot is left running unattended.
