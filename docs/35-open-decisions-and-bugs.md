# Open decisions, remaining bugs, and proposed solutions

Written 2026-12-05, after `4dceec3`. Nothing here has been implemented. This is
the list of things that need a human decision, the defects I know about and have
not fixed, and what I would do about each.

State at time of writing: `phase=listening`, `healthy=true`, heartbeat 11.6 s,
17 reconnects, equity 4,877.24, **paused**. `MIRROR_CATCHUP_EVERY_S=15`,
`MIRROR_MANAGE_EVERY_S=5`.

---

## Part 1 — Decisions that need you

### D1. The entry rule when the first target has already printed

Agreed in principle: do not enter a call whose first target is already behind
the market. The decision is **what the rule is**, because three different rules
are defensible and they behave very differently.

| rule | blocks | keeps |
|---|---|---|
| A. skip if the channel announced TP1 at or before we act | the 21.8 % of calls posted with TP1 in the same second | calls where TP1 printed a few seconds later |
| B. skip if the market is already past TP1 when we price the order | the same calls plus any call that drifted while we were late | nothing else |
| C. skip if the **remaining reward from the fill** is less than the risk from the fill | any call where slippage has eaten the trade, regardless of which target printed | calls that are past TP1 but still have a sane payoff |

**A and B are proxies. C is the thing itself.** The evidence for that is in the
two trades we just dissected:

| | `19592` | `19617` |
|---|---|---|
| published plan | 3642 / SL 3632 / TP3 3660 | 3655 / SL 3645 / TP3 3670 |
| reward:risk at the published entry | 1.80 | **1.50** |
| our fill | 3649.90 | 3662.91 |
| remaining reward from the fill | 10.10 | 7.09 |
| risk from the fill to the stop | 17.90 | 17.91 |
| **reward:risk from the fill** | **0.56** | **0.40** |

The channel's measured TP3 rate is **36.3 %**, and its stop-before-TP1 rate is
32.2 %. Under `hold_to_final` a call that reaches TP1 but not TP3 ends at
breakeven, so the break-even reward:risk is `0.322 / 0.363 = 0.89`. Both of our
fills were far below it: **0.56 and 0.40.** They were not unlucky; they were
priced to lose.

And the uncomfortable part: at its *published* entry `19617` had r = 1.50, which
clears 0.89 — so it was a thin but valid call before the bot touched it, and our
entry is what destroyed it. The destruction happened in the fill, not in the
channel.

**My proposal: C, with a threshold of 0.9 — not 2.0.** The first version of this
document said 2.0, and the measurement in `scripts/measure_rr_gate.py` shows
that was wrong by a wide margin. See "D1 measured" below. Refuse any entry whose
remaining reward to the final target is less than **0.9×** the risk from the
fill. It needs no latency assumption, no threshold on seconds, and no trust in
any stored study — it is computed from the quote, the stop and the final target
at the moment of entry.

The "be careful" you flagged is real and has three traps:

1. **Do not read "TP1 hit" from the last announcement.** A TP1 message for call
   *N* can arrive while call *N+1* is being posted. Rule A implemented naively
   blocks the new call. Any rule based on announcements has to be bound to the
   message id of its own call, not to "the most recent exit".
2. **Do not use TP1 as the reward side.** Under `hold_to_final` the first
   target is not an exit, so a plan that looks finished at TP1 still has TP2 and
   TP3 ahead. Measuring reward to TP1 would block trades that are fine.
3. **Do not apply it to the fill that is already past the final target.** That
   case is already handled by `_fill_beyond_final_target`, and the two rules
   must not both fire and produce two different stories.

### D1 measured — what the gate actually costs

`scripts/measure_rr_gate.py`, run against the live ledger: 55 calls with a full
ladder, and 9 of our own fills.

**The channel's published reward:risk is lower than this document first assumed.**
Median **1.78**, mean 2.30, minimum 1.10. 60 % of calls sit between 1.5 and 2.0.

The 2.25R quoted earlier was `median TP3 / median stop` — a ratio of medians,
not a median of ratios. On this sample the mean ratio is 2.30, which agrees with
it, while the median ratio is 1.78, because a handful of wide-stop calls pull the
mean up. The median is the honest number for "what does a typical call pay", and
it is 1.78, not 2.25.

That matters because a 2.0 threshold is not an entry guard at all — it rejects
the channel's median plan outright. On a perfect fill it would refuse **69.1 %**
of calls, permanently. It was the wrong number, produced by modelling the trade
as a binary win-or-lose, which ignores the bucket that decides everything here:
a call that reaches TP1 but not TP3 ends at breakeven, not at −1R.

With the stop parked at breakeven after TP1, the outcomes are:

| outcome | share | result |
|---|---|---|
| reaches TP3 | 36.3 % | +r |
| stops before TP1 | 32.2 % | −1R |
| reaches TP1, not TP3 | 31.5 % | 0R |

So the break-even reward:risk is `p_loss / p3 = 0.322 / 0.363 = 0.89`. Any fill
with r ≥ 0.9 is positive expectancy; below that it is not. That is where 0.9
comes from, and it is a much humbler number than 2.0.

**And the gate's cost is decided by latency, not by the threshold:**

| threshold | perfect fill | 0.05R slip | 0.20R slip | 0.61R slip (today's median) | 1.16R (today's worst) |
|---|---|---|---|---|---|
| 0.75 | 0.0 % | 0.0 % | 0.0 % | 65.5 % | 81.8 % |
| **0.90** | **0.0 %** | **0.0 %** | **3.6 %** | **70.9 %** | **85.5 %** |
| 1.25 | 3.6 % | 5.5 % | 47.3 % | 81.8 % | 85.5 % |
| 2.00 | 69.1 % | 74.5 % | 80.0 % | 85.5 % | 96.4 % |

Out of ten: **0 missed with a good fill, 7.1 missed at today's median fill.**

Our own nine fills carry a median adverse slippage of **+0.61R** and a worst of
**+1.16R**, and **4 of the 9 filled at or past TP1**. That is the whole story:
the bot is entering half a trade late, and the gate is doing nothing but
noticing.

**Conclusion: the gate is nearly free once latency is fixed and nearly fatal
while it is not.** It should be added *after* the delivery path is fixed, not
before, and 0.9 is the threshold that reflects the actual payoff structure.

### D2. Does the "wait for room" stop ever give up?

`_wait_for_breakeven_room` holds the stop move until the market is one spread
away from the fill. There is no deadline. If the spread stays wide — a news
window, a thin Friday close — the stop never arms and the trade rides to the
final target on its original stop, which is a full 1R.

That is a policy question, not a bug: waiting is safe, but "safe" here means
"unprotected as planned".

**My proposal:** bound the wait at 10 minutes. If no room appears, arm the stop
one spread *behind* the fill instead of exactly at it. It cannot be triggered by
the spread alone, it costs a fraction of a point rather than a full R, and it is
deterministic. If the market later moves away, tighten to exact breakeven on the
next pass.

### D3. What is the latency budget, and what is it worth paying for?

The listener's delivery path is a **15-second poll**, not a push. The service
log for `19617` says `channel lag 15761ms` — one poll cycle plus processing.
That is the direct cause of a 7.9-point fill on a 10-point stop.

Reducing it costs Telegram API calls. A `get_messages(limit=1)` every 3 s is
20 requests a minute per channel, which is at the edge of what Telegram
tolerates for history reads; every 2 s is likely too much.

**My proposal:** 3 s as the floor, and separately test whether push works now.
The suspected cause of push never arriving was two connections sharing one auth
key — and the leftover `relogin_session.session` that caused exactly that was
deleted in `d92eea6`. If push is alive, latency is ~0.2 s and the poll becomes a
backstop rather than the delivery path. That is worth one experiment before
tuning the poll.

### D4. How hard do we push the broker?

`MIRROR_MANAGE_EVERY_S=5`. Each pass reads positions, reads a quote, and reads
open orders per trade. That traffic earned a **Cloudflare 1015** at 09:31:55 on
2026-12-03 — and that ban is what corrupted the stop bookkeeping, not a logic
error.

Options: lengthen the cadence; read one quote per pass and share it across
trades; skip the orders read when no stop move is pending. Each of those has a
cost in reaction time.

**My proposal:** share one quote per pass, and read attached levels only when a
leg is actually being acted on. That removes roughly two thirds of the traffic
without touching the 5 s cadence.

### D5. Gate 2's threshold, which may be measuring the wrong thing

Gate 2 reads 11 of 40 resolved calls with a 58.8 % capture ratio, against a
70 % bar. But the matcher that produced that 58.8 % had two defects that were
only fixed on 2026-12-04. The number is contaminated by the bug.

**My proposal:** restart the count from the fixed matcher and treat everything
before it as calibration, not evidence. Otherwise the gate will fail on a
measurement artefact and read as a strategy problem.

### D6. What watches `/healthz` now that Render does not?

Moving `healthCheckPath` to `/livez` was right — a revoked Telegram key must not
block a deploy. But it removed the only thing that restarted a dead intake, and
a monitor on `/healthz` is now the sole reporter.

The trap: an HTTP keep-alive monitor is what got the free instance suspended
before, because it prevented the spin-down.

**My proposal:** do not ping the HTTP endpoint. Write a heartbeat row to
Supabase from inside the process and monitor *that* — a scheduled query that
alerts when `beat_at` is older than N minutes. It survives spin-downs, it does
not keep the instance awake, and it tests the same thing the operator cares
about: is the intake still receiving.

### D7. Resume, or fix first?

Every entry right now is priced at roughly 0.4–0.6 reward-to-risk because of the
15 s poll. That is negative expectancy at the channel's measured hit rate.

**My proposal:** do not resume until D3 is resolved. The bot is safe while
paused; it is not safe while entering at those prices.

### D8. Local scripts and the deployment are different broker logins

Local `.env` uses account `2509174`; Render uses `2346225`, with a different
password. This is what produced my false "your account was deleted" finding. A
local script that places an order would trade a different account than the bot.

**My proposal:** leave the credentials alone, but make the local gateway refuse
to place orders unless an explicit `RADE_ALLOW_LOCAL_ORDERS=1` is set. Read-only
inspection keeps working; accidental local trading becomes impossible.

---

## Part 2 — Bugs found and not fixed

### B1. The 15-second poll is the delivery path — **high**

`MIRROR_CATCHUP_EVERY_S=15`. Push is documented in the code as unreliable in
this deployment. So the floor on signal age is 15 s, and a 10-point stop absorbs
8 points of that as slippage. This is the entry problem. See D3.

### B2. The supervisor leaves the old thread alive — **high**

`ListenerSupervisor._check` replaces `self._thread` and starts a new one. It
cannot kill the old one, and Python gives no way to. If the wedged thread wakes
— which is exactly what happens when a socket finally answers — two runtimes
are alive at once, and both were handed **the same `MirrorListener` object** by
`start_listener_thread`. They then share `on_new`, the cursor and the
`defer_cursor_writes` flag.

The ledger suppresses duplicate `event_key`s, so the database survives. But
notification sends are not idempotent, and the cursor can be written by a
zombie.

### B3. Supervisor restarts have no backoff — **medium**

If `client_factory()` or `connect()` hangs, every 180 s the watchdog starts
another thread with another client and another event loop, for ever. There is no
cap and no delay growth. A network outage becomes a thread and socket leak.

### B4. A rate-limit ban is retried straight into — **medium**

The gateway retries reads with `READ_BACKOFF_S = 0.8` linear backoff. A
Cloudflare 1015 is a *time-based ban*, not a transient error: retrying into it
keeps it alive. There is no 1015 or 429 branch, no cooldown, and no circuit
breaker that stops the management loop while banned.

### B5. The stop buffer uses the instantaneous spread — **medium, and mine**

`_stop_buffer` reads `quote.ask - quote.bid` at that instant. During a news
spike the required room balloons and the stop waits unnecessarily; in a
momentarily tight book it arms a stop that the normal spread will hit. The
buffer should be a robust estimate (rolling median over recent quotes, or a
configured floor), not one sample.

### B6. A beat from a dead worker can satisfy the watchdog — **low**

`_beat_age` only rejects beats older than the current worker's start. A zombie
worker that wakes and writes one beat makes the *new* worker look healthy. Low
impact, but it is the same zombie as B2.

### B7. "Waiting for room" costs a quote every 5 s — **low**

The leg is retried on every management pass, and each retry re-prices the
market. It feeds B4 directly.

### B8. Latent dependency pin — **low, unverified**

`tradelocker==0.56.2` pins `python-dotenv==1.0.0` while `pydantic-settings>=2.16`
wants a newer one, and pandas/numpy are still installed though the comment that
claimed otherwise was corrected. It has not broken a build. It will break one
during a routine dependency bump.

### B9. Gate 2's capture number is not trustworthy yet — **measurement**

Not a code bug: the 58.8 % was produced by the matcher that was fixed on
2026-12-04. See D5.

### B10. One failed fetch at boot kills the listener — **high**

`Runtime.run` calls `await self.gap_fill()` **outside** any try/except
(`src/rade/observer/listener.py:714`). A single transient Telegram error at
startup propagates out of `run()`, the thread exits, and the supervisor starts a
replacement 180 s later — which fails the same way. With B3's missing backoff
that is an indefinite restart loop, each cycle logging one line.

Found while building the B6 probe: the first attempt at it produced exactly this
traceback, with the connection up and authorised.

---

## Part 2b — B6, B7, B8, decided on evidence

The earlier list graded B6 and B7 "low" and B8 "unverified". That grading was
wrong for B6 and lazy for the other two. `scripts/probe_b6_b7.py` settles them.

### B6 — **confirmed, and worse than graded. Fix.**

The probe connects, authorises, fails every poll, and receives nothing. After
35 s the state is:

```
heartbeat phase      : listening
heartbeat age        : 4.3s (fresh)
events received      : 0
errors recorded      : ['poll: ConnectionError: ...', 'poll: ConnectionError: ...',
                        'poll: ConnectionError: ...']
service health rule  : healthy=True (listener is listening)
```

`/healthz` is green with **zero messages received and three consecutive poll
failures**. The health rule tests that the loop is ticking, not that anything is
arriving — and a loop that ticks while every fetch fails is indistinguishable
from a healthy one.

This is the same blind spot as the 17-hour outage, with a different cause. The
fix is not "watch harder": the heartbeat must carry **the time of the last
successful fetch**, and health must fail when that is older than a budget the
operator sets. A ticking loop proves the thread is scheduled, nothing more.

### B7 — **dismissed as a standalone bug. Folded into D4.**

Measured cost of one management pass for a trade whose stop is waiting:

```
positions  1.2/pass   quote 1.1/pass   orders 0.3/pass   spec 0.2/pass
TOTAL      3.1/pass  = 0.62 broker calls per second at a 5 s cadence
```

The waiting leg is not the driver — `quote` and `positions` are called on every
pass whether a leg is waiting or not. There is nothing here that a
waiting-specific fix would recover. The traffic belongs to D4.

### B8 — **confirmed real, low impact. Fix eventually.**

`tradelocker 0.56.2` requires `python-dotenv==1.0.0`. `pydantic-settings 2.16.4`
requires `python-dotenv>=1.2.2`. Those cannot both hold, and the project asks
for both (`requirements-mirror.txt`: `pydantic-settings>=2.2`,
`tradelocker>=0.56,<0.57`).

A dry-run resolve shows what pip does about it:

```
INFO: pip is looking at multiple versions of pydantic-settings ...
Downloading pydantic_settings-2.16.3 ... 2.16.2 ... 2.16.1 ... 2.16.0 ... 2.15.0
Would install ... pydantic-settings-2.15.0 ... python-dotenv-1.0.0 ...
```

So the build works by backtracking one minor version and silently installing an
older library than the range asks for. Nothing is broken today. The cost is a
slow resolve and a dependency graph that is decided by backtracking rather than
by intent — and the next `python-dotenv` bump breaks the build outright.

The honest fix is to stop expressing a range the resolver cannot honour: pin
`pydantic-settings` at the version that actually installs, with a comment saying
why, or drop it if `BaseSettings` is not load-bearing.

---

## Part 3 — What I would do, in order

1. **Test whether push delivers now** (one experiment, no code change). The
   duplicate session that was the suspected cause is gone. If push works, the
   entry problem largely dissolves and D1 becomes a backstop.
2. **Set `MIRROR_CATCHUP_EVERY_S=3`** regardless. It is a config change and it
   removes 12 of the 15 seconds.
3. **Make health mean "receiving", not "ticking" (B6).** Add
   `last_success_at` to the heartbeat and fail health when it is stale. Until
   this exists, every other fix is unmonitored.
4. **Wrap the boot fetch (B10)** so one transient error does not kill the
   listener, and add the restart backoff (B3) so a failure loop cannot spin.
5. **Add the reward:risk gate (D1 rule C, threshold 0.9)** at pre-trade, and
   re-check it against the fill. Log the refusal with the numbers, so the
   decision is auditable rather than mysterious. Do this *after* step 2 — at
   today's latency it would refuse seven calls in ten.
6. **Fix B2 with a generation token.** Each spawn gets a generation number; a
   runtime whose generation is superseded stops processing and stops writing.
   This is the only way to neutralise a thread you cannot kill.
7. **Fix B4** — a 1015 branch that sleeps a cooldown and skips the pass instead
   of retrying into the ban, plus one shared quote per pass (B7's traffic).
8. **Bound the stop wait (D2)** at 10 minutes, then arm one spread behind the
   fill.
9. **Move monitoring to a Supabase heartbeat row (D6)**, and leave `/healthz`
   for humans.
10. **Restart the Gate 2 count (D5)** only after all of the above is live, so
    the measurement is of the system that will actually run.
11. **Pin `pydantic-settings` honestly (B8)** at the next dependency touch. It
    is not urgent and it is not imaginary.

---

## Part 4 — Delivery plan: two batches

The split is by **risk to trading behaviour**, not by file. Batch 1 changes what
the bot *knows*; batch 2 changes what the bot *does*. Nothing in batch 1 can
alter a trade decision, so it can ship while the bot is paused without any
question about whether it moved a fill.

### Batch 1 — make the intake observable and survivable

| item | file | method | proof |
|---|---|---|---|
| **B6** health means "receiving" | `listener.py`, `service.py` | heartbeat gains `last_success_at` and `last_success_message_id`, written on every successful fetch (an empty fetch counts — a quiet channel is not a broken one). `_listener_health` fails when that stamp is older than `MIRROR_INTAKE_MAX_AGE_S` (default 300). | deaf client goes unhealthy after the budget; healthy client stays green; quiet-but-connected channel stays green |
| **B10** boot fetch cannot kill the listener | `listener.py:714` | wrap the first `gap_fill()` in try/except: log it, mark the run degraded, and fall into the loop so the poll retries from the persisted cursor. Clear the flag on the first successful poll. | first fetch raises → runtime reaches `listening` instead of raising; health reads degraded until a poll succeeds |
| **B3** restart backoff | `listener.py` supervisor | `delay = min(60, 5 × 2^(n−1))`; `_consecutive_restarts` resets after 10 minutes of healthy beats. | repeated exits are spaced, not immediate; a healthy worker is never restarted |
| **B2** superseded workers go quiet | `listener.py` | `MirrorListener` carries a generation counter; each spawn increments it; `on_new`/`on_edit` return a `superseded` disposition without touching the ledger or the cursor when their generation is stale. | two runtimes, the older one fed a message → nothing written, nothing notified; the newer one processes it once |

Why together: B3 and B2 are the same failure from two sides. Backoff without a
generation token means more restarts and therefore more zombies; a generation
token without backoff means one zombie instead of a stream of them.

**Batch 1 acceptance:** suite green, deployed, `/healthz` shows
`last_success_at` advancing, and a deliberately broken fetch on a local run turns
health red within the budget. No trading code touched.

#### Batch 1 — built, and what actually shipped

Written on 2026-12-05, bot paused. Suite: **728 passed** (718 before, 10 new).
Ten new tests, and each was checked against the old code with `git stash` where
the behaviour could be isolated.

| item | what is in the tree | tests |
|---|---|---|
| **B6** | `Runtime.last_success_at` is stamped by `note_delivery()`, called from a completed `gap_fill()` (empty fetch included) and from a push delivery. `heartbeat()` writes `last_success_at`, `intake_age_s`, `delivered_push`, `delivered_poll`, `generation`. `_listener_health` fails on a missing stamp past startup grace, or a stamp older than `MIRROR_INTAKE_MAX_AGE_S` (300). `/healthz` now exposes those three fields so the claim is checkable from outside. | `test_healthz_is_503_when_nothing_has_been_fetched`, `test_healthz_is_ok_when_a_fetch_completed_recently`, `test_a_quiet_channel_is_not_an_outage`, `test_healthz_is_503_when_no_fetch_ever_succeeded`, `test_a_completed_fetch_counts_as_a_delivery_even_with_no_messages`, `test_the_poll_and_the_push_path_are_counted_separately` |
| **B10** | The boot `gap_fill()` is wrapped. A failure logs, sets `reconnect_failed`, and falls into the loop; the poll retries from the persisted cursor and the first success clears the flag and logs `intake recovered`. | `test_a_failed_first_fetch_does_not_end_the_run` |
| **B3** | `ListenerSupervisor` spaces replacements `5, 10, 20, 40, 60, 60…` s via `_next_spawn_at`, and resets `consecutive_restarts` after 600 s of healthy beats. | `test_the_supervisor_backs_off_between_replacements` |
| **B2** | Each spawn takes a generation number; the runtime compares it through `generation_of`. A superseded runtime returns `{"status": "superseded"}` from the handler, does not replay in `gap_fill`, does not advance the cursor, and refuses to write the heartbeat. Handlers are registered as `functools.partial` so Telethon can still remove them by identity. | `test_a_superseded_runtime_stops_processing`, `test_a_superseded_runtime_does_not_write_the_heartbeat` |

Two corrections to the plan above, recorded rather than quietly dropped:

- `last_success_message_id` was not added. The cursor file already records the
  highest handled id, and a second copy in the beat is one more thing that can
  disagree with it. `delivered_poll` answers the question the id was for.
- `/healthz` had an existing test asserting its exact key set, guarding against
  leaking channel data. That assertion was **widened deliberately**, not
  deleted: the three new fields are intake counts, not content, and without them
  batch 1 cannot be verified from production.

Still open on batch 1: deploy, then confirm `last_success_at` advances on the
live service.

### Batch 2 — change what the bot does with a signal

| item | file | method | proof |
|---|---|---|---|
| **D3** latency | `listener.py`, config | log `delivered_by` (`push` or `poll`) per message; deploy and watch for a few hours. Push works → keep a 60 s poll as backstop. No push → `MIRROR_CATCHUP_EVERY_S=3`. | the log shows which path delivered, and `channel lag` drops from ~15 s to the poll interval or below |
| **D1** reward:risk gate, 0.9 | `engine.py` | pre-trade: `r = |final − quote| / |quote − stop|`; refuse below `MIRROR_MIN_ENTRY_R` naming the numbers. Re-check against the actual fill in `confirm_fill` and flag if it fell below. Reward is measured to the **final** target, never TP1. | 0.89 refuses, 0.91 passes, both sides; no double-fire with `_fill_beyond_final_target` |
| **D2** bounded stop wait | `engine.py` | after `MIRROR_STOP_WAIT_S` (600) from the first `stop_waiting`, arm the stop one spread **behind** the fill instead of at it. | with a frozen spread the stop arms at the deadline; with room it arms immediately |
| **B4** rate-limit branch | `gateway.py`, `engine.py` | 429 or a 1015 body raises `BrokerRateLimited`; the manager enters a cooldown (60 → 120 → 300 s) and skips passes instead of retrying into the ban. | a rate-limited broker produces one cooldown, not a retry storm || **B5** robust spread | `engine.py` | rolling median of the last 20 spreads, floored at one tick, instead of the instantaneous quote. | a single spiked quote does not inflate the buffer |
| **B7** one quote per pass | `engine.py` | fetch the quote once in `manage()` and pass it down. (3.1 calls/pass measured; this removes ~1.1 of them.) | call count per pass drops, measured with the same probe |
| **B8** honest pin | `requirements-mirror.txt` | pin `pydantic-settings` at the version that actually installs, with the reason in a comment — or drop it if `BaseSettings` is not load-bearing. | `pip install --dry-run -r` resolves with no backtracking |
| **D6** monitoring | new table + job | write a `service_heartbeat` row every 60 s; alert when `beat_at` is older than 5 minutes. | needs a destination for the alert before it can be built |

#### D3 — shipped: the poll is 3 s, and it slows itself down

`MIRROR_CATCHUP_EVERY_S` 15 → 3. The poll is the only delivery path ever
observed (`delivered_push` has read 0 on every measurement), so the interval
*is* the latency: 15 s was most of the lag that filled `19592` 6.3 s and `19617`
15.8 s late, the latter at 1.91 past its own first target.

It is not free, so it is not a fixed number:

| rule | why |
|---|---|
| on a flood wait, sleep exactly the demanded time | polling through it is how a short wait becomes a long ban |
| then double the interval, never shorter than the wait | the poll adapts instead of repeating the offence |
| ceiling 60 s | a permanent limit must not turn the poll into a near-reconnect |
| after 20 clean fetches, halve it | backing off for ever would quietly reinstate the 15 s poll |
| a flood wait is **not** a connection failure | it must not turn the intake red and page the operator |
| a flood wait is **not** a delivery | the fetch did not happen, so the stamp must not move |

`/healthz` reports `poll_interval_s`, so the effective interval is observable
rather than inferred from configuration — the same discipline as B6.

**Measured after the deploy — and my first reading of it was wrong.** With the
interval at 15 s the fetch stamp advanced every **30.4 s**, exactly, with
nothing in the log. I concluded Telethon was absorbing a flood wait
(`flood_sleep_threshold` defaults to 60 s). That was wrong. The 30 s was the
**heartbeat write interval**: the file carries `last_success_at`, so the stamp
is only as fresh as the last beat, and a poll running at any speed measures as
30 s through it.

The real numbers, once the interval was 3 s and `fetch_s` existed:

| measured | value |
|---|---|
| poll interval | 3.0 s |
| one fetch costs | **0.19 s** |
| fetches in 110 s | 38 (≈2.9 s apart) |
| flood waits | **none** — no `poll took` line, no wait logged, interval never widened |
| `delivered_push` | still 0 |

So the poll does run every 3 s, a fetch is cheap, and Telegram is not rate
limiting at that speed. D3's premise was right; my diagnosis of the 30 s was
not, and the correction is the useful part: **the file's beat interval was
masquerading as the fetch cadence.**

Three changes, one of which is the actual fix:

| finding | change |
|---|---|
| the beat was 30 s, so the stamp was up to 30 s stale and a 3 s poll measured as 30 s | `HEARTBEAT_INTERVAL_S` 30 → 5 |
| the fetch cost was unmeasured | the poll is timed; `fetch_s` is in the heartbeat and on `/healthz`; a fetch slower than its interval is logged |
| a flood wait would still be invisible | `connect()` sets `client.flood_sleep_threshold = 0`, so a wait surfaces as an exception this runtime logs and honours instead of one Telethon swallows |

The third is defensive, not the cause of anything measured here — no flood wait
has been observed. It stays because a wait nobody can see is the same class of
problem as the 17-hour outage: green everywhere, wrong underneath.

**Not settled:** `delivered_push` is still 0, but no message has arrived while
the counters were being watched, so it remains unproven rather than disproven.
The first real signal decides whether push works and whether 3 s is the floor or
a backstop.

Also learned: a blueprint `value:` change in `render.yaml` **does not reach an
existing service on redeploy**. `MIRROR_CATCHUP_EVERY_S` stayed at 15 through
the deploy that shipped the new code. `PUT /v1/services/{id}/env-vars/{KEY}`
sets one key without touching the rest — unlike the collection `PUT`, which
replaces the whole set and, because the `GET` omits every `sync: false` secret,
would delete the Telegram and Supabase credentials.

Eleven tests in `tests/test_mirror_listener.py`. The blueprint change tripped
`test_config_agreement`, which is the guard doing its job: `render.yaml` and
`scripts/update_render_env.py` both described the interval and only one was
updated. Both say 3 now.

#### B4 — shipped, and narrower than planned. B7 — measured, and already done

**B4 was mostly already there.** The gateway has had an edge breaker since
`b0df6ac`: two consecutive transient refusals open it, and each further refusal
extends the cooldown 60 → 120 → 180 → 240 → 300 s. What was missing was not the
cooldown but the *distinction*: every failure arrived as `BrokerError`, so the
manager could not tell "the edge refused the request before it left the process"
from "the broker answered with something unusable". It reported the first as a
trade failure on every five-second pass — twelve lines a minute about a position
that was still correctly protected by its attached stop.

| change | why |
|---|---|
| `BrokerRateLimited(BrokerError)` | a subclass, so every existing `except BrokerError` still catches it |
| `_edge_guard` and a refused `_read` raise it | the refusal is aimed at the caller, not at the request |
| `"1015"` added to the transient markers | the Cloudflare page usually matches on HTML or "Access denied", but a bare status line did not — and 1015 is what closed a trade on 2026-12-04 |
| `_position_for` and the quote read re-raise it | otherwise the subclass is swallowed and becomes "positions unreadable", which is the bug again in a new coat |
| `manage()` stops the pass and does not count an error | trying the next trade would be refused identically; nothing about any trade failed |
| `_report_rate_limit` throttles to one line a minute | an open breaker lasts minutes; one line a pass buries the first |

The edge's own words are kept in the message. `"Access denied"` and `"error
1015"` are the difference between a throttled account and a blocked one, and
that detail is what the operator needs.

**B7 was already satisfied and I am not refactoring it.** Measured with the
census probe: 11 quotes over 10 management passes. Ten of those are the one
quote each pass needs; the eleventh is the *entry* path, where a fresh quote is
correct — an entry must be priced at the moment of entry, not from a value read
earlier. There is no second quote inside management to remove. The earlier
"1.1 per pass" was the entry path being counted, not a leak.

Evidence: 4 new gateway tests and 4 new engine tests, and all four engine tests
were confirmed to fail with the two `except BrokerRateLimited: raise` clauses
removed. 766 tests in total.

#### D2, B5, B8 — shipped together

**D2 — the stop wait has a deadline.** `_wait_for_breakeven_room` had none. With
a wide spread the stop never armed and the trade rode to the final target on its
original stop, a full 1R away — safe from the spread, but unprotected as planned.

After `MIRROR_STOP_WAIT_S` (600) the stop is armed one spread **behind** the
fill: outside the spread, so the next tick cannot take it, at a fraction of a
point rather than a whole R. It is recorded as `stop_armed_behind_fill`, and the
message says "one spread behind breakeven 3909" rather than claiming breakeven.
The deadline runs from the **first** `stop_waiting` transition, not from the last
pass, and the wait message now says how much of the budget is gone.

**B5 — the stop buffer has a floor.** It used the instantaneous spread, which is
my bug: one quote reporting a locked or crossed book collapses the buffer to a
tick, and a buffer of one tick arms a stop at the fill — precisely the failure
that closed 19617. The buffer is now `max(median of the last 20 readings,
current, tick)`.

The median is a **floor, not a replacement**, which is a deviation from the plan
as written ("a single spiked quote does not inflate the buffer"). The two errors
are not symmetric: understating arms a stop inside the spread and loses money,
overstating only delays the move — and D2 now bounds that delay. So a genuinely
wide market still raises the buffer, and the median only covers the case where
the current reading is spuriously narrow.

**B8 — the pin is honest.** `tradelocker 0.56.2` pins `python-dotenv==1.0.0`
while `pydantic-settings 2.16` needs `>=1.2.2`. Left open, pip backtracked to
`pydantic-settings 2.15.0` on every build — working, but with a warning on each
deploy and nothing saying why. Both are now pinned to the pair that resolves,
with the reason in the file, and `pydantic-settings` cannot simply be dropped:
`rade.config.settings.BaseSettings` is imported by the gateway, the quote
provider, the service and the store. Verified with a clean
`pip install --dry-run --ignore-installed`: no backtracking, and it lands on
exactly the pinned versions.

Evidence: 6 new tests, and both directions were checked — disabling the deadline
fails the deadline test, and removing the median floor fails the locked-quote
test with a buffer of 0.01 instead of 0.20.

#### D1 — shipped: the entry floor

`MIRROR_MIN_ENTRY_R` = **0.9**, applied to every new entry.

    r = (final_target − price_we_would_pay) / (price_we_would_pay − stop)

Measured at pre-trade, from the same quote the order is priced at, so it needs
no latency assumption and no trust in any stored study. Refused entries are
recorded as `entry / below_min_r` with the quote, the stop, the final target,
the remaining reward, the risk, `r`, the floor **and the published entry** in
the payload — the gap between the published entry and our price is the evidence
that the call was destroyed by the entry, and it has to survive in the record
without re-deriving the quote months later.

Three decisions inside it, all of them the doc's own traps:

| trap | how it is handled |
|---|---|
| "TP1 hit" is not a property of *this* call | not used at all. Nothing reads announcements, so a TP1 message for the previous call cannot block the next one |
| the reward side must not be TP1 | it is the **final** target. `hold_to_final` never exits at TP1, so measuring to it would refuse trades with two targets still ahead |
| must not double-fire with `_fill_beyond_final_target` | the gate refuses to judge a market already at or past the final target (`remaining <= 0`). The pipeline sends that case to a human, and a *fill* that slips past it is `_fill_beyond_final_target`'s story. One trade, one story |

That last one is not only test-preserving: if the quote is past the target but
the fill comes back better, the trade is fine, and a quote-based refusal would
have thrown it away. The fill decides.

**The fill is re-checked, and not acted on.** `confirm_fill` computes the same
ratio from `fill_price` and, when it is below the floor, records
`fill / below_min_r` and sets the note. It does **not** stop management: the
position exists, and closing it at a loss to punish the entry is worse than
managing the thin edge it was opened on. The point is that a thin fill is
visible afterwards instead of being inferred.

The 0.9 is arithmetic, not taste. Under `hold_to_final` the outcomes are
+36.3 % reaching TP3, −32.2 % stopping before TP1, and 31.5 % reaching TP1 and
ending at breakeven, so break-even is `0.322 / 0.363 = 0.89`. It is slightly
conservative for a one-target call, where reaching TP1 *is* reaching the final
target and the breakeven bucket does not exist; a uniform floor was chosen over
a per-call-ladder floor because the split is not measured well enough to justify
two numbers.

**The cost of the gate is decided by latency, and that is now measurable.** At
the 15 s poll it would have refused 70.9 % of calls; at a perfect fill, 0 %. The
poll is 3 s now (D3), and this deploy is what turns that claim into data: the
refusals themselves are the measurement. If most calls are refused at 3 s, the
latency is still the problem and the gate is only making it visible — which is
the correct order of operations, because a refused trade costs nothing and a
0.4R fill costs an R.

**What changed in the tests, and why that is not a cover-up.** Six existing
tests entered deliberately late — a fill past TP1, or a price with 5.00 of
reward against a 10-point stop — to exercise the *management* path. The floor
now refuses those entries before an order exists, so those tests pass
`min_entry_r=0.0` with a comment saying which rule they are isolating. The
management behaviour they cover is still reachable and still tested: a quote can
pass the floor and the fill slip below it, which is exactly what the new
`test_a_fill_below_the_floor_is_recorded_and_still_managed` does.

The rehearsal in `scripts/simulate_live_config.py` was **not** switched off. It
reads `MIRROR_MIN_ENTRY_R` from the blueprint like every other production
number, and three of its expectations changed because the bot's behaviour
changed: a stop of 18–30 points (r 0.83 → 0.50), 15–20 points of favourable
drift, and "market already past TP1" are now refused. That last case used to be
documented as "the gate is gone; the ceiling sizes it to 0.01" and is now
"r = 0.17 to the final target, under the 0.90 floor" — which is the case this
whole item was written for.

Evidence: 11 tests in `tests/test_entry_gate.py`. With the gate disabled, the
four behavioural tests fail (`executed is True`, note empty) and the seven
structural ones still pass, which is the check that they are testing the gate
rather than the setup. 783 tests in total.

#### D7 — resumed, on the two things it was waiting for

The switch was thrown on 2026-12-03 at 09:53 with the reason "Soo we can tune
some". It was cleared on 2026-12-06 at 01:54, after D3 (a 3 s poll) and D1 (the
0.90 entry floor) were both deployed and **verified from the running process**:

```
entry floor: r >= 0.90 from the price we pay to the final target, or the entry is refused
listening; poll every 3s, reconnect every 900s; execution path active
```

`/api/status` reports `execution.paused: false` and `guards.entry_floor_r: 0.9`
read from the live service, and `/healthz` shows `poll_interval_s: 3.0`,
`fetch_s: 0.12`, `last_success_at` advancing every few seconds.

The switch is one row in `mirror_control` and the engine reads it before every
order, so no restart was needed. `scripts/set_pause.py` now does it through
`SupabaseLedger.set_paused` — the same code the dashboard path uses — and reads
the credentials from the deployed service rather than `.env`, because the local
file points at a different broker account (D8). It prints the row before and
after, so "I resumed it" is a claim with two readings behind it.

**What is now unproven rather than decided:** whether 0.9 is a seatbelt or a
tourniquet. At a perfect fill it refuses 0 % of calls and at 15 s of latency it
would refuse 71 %; at 3 s nobody knows yet. The first few real signals answer it
in the log — `[BLOCKED]` lines carry the r they refused on, and the fill
re-check records `below_min_r` when the quote passed and the fill did not.

#### A note on the test suite

Deduplicating the test files removed **26 shadowed copies** of tests across
`test_execution`, `test_mirror_listener`, `test_mirror_service`,
`test_mirror_pipeline` and `test_sizing`. They came from the same append
mistake, and a duplicate function name in Python silently replaces the earlier
one, so those copies had never run. The suite count is unchanged by removing
them, which is the proof they were dead rather than passing.

#### D6 — built differently, and why

The plan above was written before B6 landed, and B6 changed the premise. A
`service_heartbeat` row in Supabase existed to answer "is the process alive and
receiving", because `/healthz` could not be trusted to say so. `/healthz` can
now be trusted, so the table would be a second source of truth that can
disagree with the first. It was dropped.

The alerter is a thread **inside the service** (`intake_alert.py`), because the
failure that cost 17 hours was a wedged listener inside a *live* process: the
HTTP server answered and `thread_alive` was true. Nothing outside could tell
that apart from a quiet channel, and nothing outside could say why. This reads
the same fetch stamp the health rule reads and quotes the reason.

| behaviour | value |
|---|---|
| check interval | `MIRROR_ALERT_EVERY_S`, default 60 |
| first alert | as soon as health is unhealthy - the same budget `/healthz` uses, so the two can never disagree |
| repeat while still down | every `MIRROR_ALERT_REPEAT_S`, default 1800 (a 40-minute outage is 3 messages, not 40) |
| recovery | one message, then silence |
| a failed send | retried next cycle; never recorded as sent |
| boot | silent for the first interval, so a deploy does not page |
| shutdown | `stop()` before the process exits, so a restart is not an outage |

**What this does not cover:** the whole process dying. Nothing inside a dead
process can report its own death. That case is what `/healthz` is for, and it is
now honest - the external monitor already pointed at it is the answer, and it
needs configuration rather than code.

Evidence: 18 tests in `tests/test_intake_alert.py`; an end-to-end run against a
real `MirrorService` with a beat 41 minutes stale produced HTTP 503 and one
alert reading "no successful fetch for 2460s (limit 300s)", then held on the
next check. The Telegram leg is the same `notifier_from_env()` object the
startup report uses, and the deploy log shows `startup report sent: True`.


**Batch 2 acceptance:** suite green, deployed, and one live signal observed end
to end with the lag, the fill, the r at entry and the r at fill all in the log.

### Order inside batch 2

D3 first and alone — everything else in batch 2 is measured against the fill,
and measuring against a 15-second fill is what made the first version of this
document wrong. Then B4 + B7 (traffic, so the broker stops banning us), then D1,
then D2 and B5, then B8, then D6.

### Open inputs before batch 2 can finish

1. **D3** — whether to spend a deploy on an instrumented build and watch, or go
   straight to a 3 s poll and skip the experiment.
2. **D6** — where an alert should land (Telegram, email, a log the operator
   reads).

---

## Part 5 — The first live trade, and what it proved

2026-12-06, the first call after the resume. It made money and it was still
wrong, in two ways that the suite could not see because the suite tested the
policy the code claimed rather than the policy it ran.

```
message 19739   published 23:18:25   received 23:18:26.7   (1.7 s, push)
sell 0.02       published 3811 / stop 3820 / targets 3800, 3795, 3790
filled 3804.4   r at the fill = 14.4 / 15.6 = 0.92  (floor 0.90)
TP1 3800 hit    23:24:21             stop moved to 3800
closed          23:24:29 at 3800.01  +$8.78
final target    3790                 would have been +$28.80
```

### E1. `hold_to_final` exited at TP1 — **high, fixed**

`_hold_to_final_plan` built its first leg as `STOP_TARGET` with
`stop_after_value = first`, which moves the stop **onto the first target**. At
the instant price touches that target, a stop sitting on it is at the market, so
the first tick back closes the position. The docstring said "hold through the
first target"; the code exited at it, eight seconds later, in the one live trade
it had ever been given.

The fix is `STOP_BREAKEVEN`: the stop goes to our own fill, which removes the
risk and leaves the reason for holding intact. The trade above would still be
open, waiting for 3790.

Two consequences worth recording:

- The status label is unchanged (`stop_moved_to_breakeven`), but the message is
  now accurate. `_repair_losing_stop` was written to describe a *rescue* — "that
  level is behind our fill" — and every ordinary hold-to-final move now passes
  through it, so the wording branches on whether anything was actually rescued.
- A move that would *widen* the risk no longer halts management; it keeps the
  tighter stop it already had and keeps managing. That is the repair path's
  judgement, and it is the safer of the two: freezing the trade would leave a
  position nobody moves, protected at least as well as the plan asked for. The
  refusal is still recorded and still notified.

### E2. A broker refusal was believed over the broker's levels — **high, fixed**

The engine sent the move to 3800, the broker answered *"refused"*, and the
engine deferred. The position then closed at 3800.01 and the broker's own order
history showed a stop filled there: the move had landed. The ledger kept a stop
of 3820 — a stop that cannot close a short at 3800.01.

The breakeven path has re-read the levels since 2026-12-03 for exactly this
reason; the general path had not. Both now ask the broker what it carries before
concluding anything, and the repair path now also handles the position going
while the move is in flight, which is RADE-22773cde's failure and was reachable
again the moment TP1 started routing through it.

### What this says about the suite

788 → 789 tests, and 14 of them changed or were added here. Every one was
checked in both directions: reverting the ladder fails three, reverting the
engine fails two. The old suite asserted `stop_after_kind == "target"` — it
encoded the defect as the expectation, which is why 783 passing tests said
nothing about the thing that actually happened.

The lesson is not "write more tests". It is that a test asserting the shape of
a decision cannot tell you whether the decision is right, and the first live
trade can. Batch 2's acceptance criterion — "one live signal observed end to
end" — is what surfaced this, in the first hour it was allowed to run.

---

## Part 6 — The second live trade, and the policy it changed

`RADE-17b4ea5b` (message 19753), 2026-12-07.

    published sell 3790, stop 3800, targets 3786 / 3780 / 3770
    filled 3784.83 at 08:14:16        -> 5.17 better than the call,
                                         1.17 *past* TP1
    TP1 leg fired 08:14:21            -> asked for a stop at 3784.83
                                         market was 3784.92 -> refused
    stop stayed at 3800
    closed by hand 08:21:46 at 3791.59 -> -$13.66
    price then fell to 3771.73 by 09:54, 1.73 from the final target

### The refusal is arithmetic, not a race

For a short, a stop must sit **above** the market. We filled at the bid 3784.83
and the ask was 3784.92, so breakeven was below the market and could not be
armed. It could only have armed after price gave back the whole 1.17 points of
gain, which it did not do.

This is not occasional. Whenever the fill is better than TP1 — and our fills
come in 5–7 points better than the published entry, because the channel posts
after the move has begun — TP1 sits *above* the fill, so at the moment the leg
fires the market is above breakeven too. The move can never succeed.

The old rule had the opposite problem: it armed the stop *on* TP1, which is an
exit at TP1 (Part 5).

### What the trade actually did

| action | result |
|---|---|
| leave the stop at 3800, don't close | stop never hit (high 3797.82); price fell to 3771.73; **+$26.20 at the low, +$10.52 now** |
| stop to market + spread | taken out at 08:15, **−$0.36**, misses the move |
| stop to TP1 (old rule) | taken out at 08:15, **−$2.34**, misses the move |
| closed by hand at 3791.59 | **−$13.66** |

Both "fixes" would have been worse than doing nothing. The refusal kept the
position alive through the 3797 retrace and into the fall. The loss came from
the manual close, not from the bot: nothing in `src/` calls `close_position`.

### The change

The stop move now happens at **TP2**, not TP1.

- TP1 has no leg at all. It is held through in full, which is what the policy
  says.
- At TP2 breakeven is far behind the market and arms as a valid stop with room
  to spare. TP2 sits 1.0R from the entry on this call and 1.40R on the
  channel's median call.
- The entry floor covers the rest. A fill at TP2 has
  `r = (final - TP2) / (TP2 + 1R)` — 0.50 here, 0.35 on the median call, both
  far under the 0.9 floor — so such a fill is refused at entry and the stop
  move cannot be overtaken. On this call r = 0.9 is a fill of 3784.21, which is
  4.21 points on the safe side of TP2.
- The floor stops covering it once TP2 sits within about 0.6R of the entry.
  Below that a fill can land past TP2 and the move is refused — and that is
  not a fault: the stop stays at the trade's own 1R, which is the risk it was
  sized for, and the message now says so.

With one or two targets there is no intermediate target, so no stop move is
invented and the broker's target closes the trade.

### Two record defects, also fixed

1. **The close note asserted a cause it had not checked.** It read "the
   broker's attached target or stop took it" while both attached orders sat
   cancelled with zero filled and a market order had closed the position from
   outside the manager. It now names the level when the broker's history shows
   a filled stop or target, and otherwise says the position closed outside the
   manager.
2. **The `[STOP NOT MOVED]` message read like a fault.** It said the stop had
   not moved and nothing else, and that is the message the operator acted on.
   It now states that this is the plan working, that the risk is the stop
   already attached, and to leave the position alone.

### What this says about the suite

793 → 794 tests. Three new tests were written first and watched fail on the old
code; 31 existing tests encoded the TP1 trigger and were re-pointed at TP2,
including the fixture that filled at the published entry — the one geometry the
live trade never produces.

Every change was checked in both directions: reverting `ladder.py` fails three,
reverting `engine.py` fails three. `scripts/prove_breakeven_refusal.py`
reproduces the old refusal and the new acceptance from the production functions.
