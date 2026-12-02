# 30 — Gate 4 residual-gap acceptance

**Status:** accepted, demo account only. **Date:** 2026-12-02.
**Scope:** the demo copier on Render's free plan. This document does **not**
authorise Gate 5 (the funded account).

## What Gate 4 asked for

`docs/22-architecture-and-gates.md` §Gate 4 states the constraint and the
options:

> "For a copier holding a position it is not [acceptable]: a spin-down during an
> open trade stops the ladder being managed. This must be resolved before Gate 5,
> and the options are a paid always-on instance, **an external pinger with the
> residual gap accepted in writing**, or a host that does not spin down."

This is the second option. The gap is accepted here, in writing, with its size
measured rather than assumed.

## The gap, measured

| Fact | Value | Source |
|---|---|---|
| Host | Render free web service, `srv-dbsaork9v7es73c6hheg` | Render API |
| Keep-alive | UptimeRobot, HEAD `/healthz`, ~5 min | operator |
| Allowance | 750 instance hours / **workspace** / month, shared | `render.com/docs/free` |
| Free services in the workspace | 7 | Render API |
| Cost of one always-awake service | ~720 h/month | 24 h × 30 d |
| Longest observed gap | **77 h 29 m** (2026-11-27 19:17 → 2026-12-01 00:46) | Render events |

December has 31 days = 744 h. One always-awake service therefore consumes
essentially the whole 750 h allowance, leaving roughly **6 hours** for every
other free service in the workspace combined. If any of the other six stays
awake for more than that, Render suspends **all** free services until the 1st
of the next month.

The 77-hour gap is the evidence that this is not theoretical. During it the
listener did not run, the cursor did not advance, and no ladder step could be
taken.

## What is accepted

1. Render may suspend every free service in the workspace without notice when
   the monthly allowance is exhausted, and may restart the instance at any time
   regardless of the allowance.
2. During such a gap the bot does **not** manage an open trade: no breakeven
   repair, no stop move after a target, no announcement-driven exit.
3. Protection during a gap is limited to what is attached **at the broker**:
   the stop and the final take-profit that were placed with the order. Those
   survive the process, because the broker holds them, not the bot.
4. A gap can therefore convert a managed trade into a trade that simply sits
   until its broker-side stop or target is touched.

## What is not accepted, and stays blocked

- **Gate 5 / the funded account.** This acceptance is scoped to the demo
  account (`TRADELOCKER_ENV=demo`, destination BLBRY / 2346225). Running a
  funded account on a host that can disappear for days is not covered by this
  document and must not be inferred from it.
- **Raising risk to compensate.** The per-trade ceiling ($30), the daily loss
  breaker (1%) and the drawdown breaker (3.35%) stay as they are. A host that
  can vanish is a reason for less risk, not more.

## Manual close runbook

`POST /api/pause` stops **new** orders and deliberately leaves open trades
managed. It is not a flatten, and there is no flatten endpoint by design
(`docs/22`, "Kill switch"). Closing by hand is therefore the operator's job:

1. **Stop new entries.** `POST /api/pause` with a reason, bearer token.
   Confirm `paused.paused == true` in the response.
2. **Find what is open.** `GET /api/trades`, and take any trade whose `state`
   is not terminal and which carries a `broker_position_id`.
3. **Close it at the broker.** Close the position in TradeLocker directly.
   The bot cannot do this for you.
4. **Record it.** Append the manual close to that trade's row (`note`) and to
   `mirror_transitions`, so the ledger does not claim the bot closed it.
5. **Verify flat.** Re-read `/api/trades` and the broker's position list. A
   trade left in an unverified state is the one outcome this runbook exists to
   prevent.
6. **Resume only after** the position is confirmed flat.

## Review triggers

This acceptance expires when any of these happens:

- the service moves to a paid instance or a host that does not spin down;
- the workspace gains another always-awake free service;
- a gap occurs while a position is open (that becomes an incident, not an
  accepted risk);
- Gate 5 is proposed.

## Consequence for the evidence

Every gap costs shadow samples: an announcement that arrives while the process
is down can never resolve its call, so those calls stay `resolved: false`
permanently. The Gate 2 sample therefore accumulates more slowly than the
channel's call rate, and the 40-resolved-call threshold must be read as
"40 resolved", never as "40 calls".
