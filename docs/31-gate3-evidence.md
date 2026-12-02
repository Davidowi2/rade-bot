# 31 — Gate 3 evidence

**Date:** 2026-12-02. **Scope:** the demo account and the engine's own
decisions. No order was submitted by either probe.

Gate 3 in `docs/22` asks for a re-run of the case matrix "against the new
fixed-lot spec and the settled exit policy, because changing either changes
every money number and every exit". This is that re-run, split by what each
case actually needs.

## Part A — intake and sizing (14 cases, real demo broker)

`scripts/probe_intake_cases.py`, evidence
`docs/evidence/intake-cases-2026-12-02T02-03-00Z.json`.

Runs against the **destination** account: `BLBRY`, account `2346225`, equity
4862.55, `max_lot` 40, `lot_step` 0.01, sizing `fixed_lots 0.02 / $30`.
The broker is wrapped so `place_market`, `modify_position` and
`close_quantity` raise, and the account is counted before and after.

| case | expected | observed |
|---|---|---|
| delayed signal (10 min late) | `stale` | `stale` |
| stale quote (60 s, 5 s budget) | `blocked` | `blocked` |
| crossed book | `blocked` | `blocked` |
| quote timestamp from the future | `blocked` | `blocked` |
| market already through the stop | `blocked` | `blocked` |
| edited signal (revision 1) | `manual_review` | `manual_review` |
| malformed signal (no stop) | `manual_review` | `manual_review` |
| stop risk above the ceiling (40-point stop) | `blocked` | `blocked` — "the smallest tradeable lot 0.01 would risk $40.08 … above the $30.00 per-trade ceiling" |
| lot below the minimum (0.005) | `blocked` | `blocked` — not representable on the step |
| lot above the maximum (80) | `blocked` | `blocked` — "above the broker's maximum of 40" |
| lot off the step (0.015) | `blocked` | `blocked` |
| excessive spread | `blocked` | `blocked` at `max_spread` |
| excessive slippage | `blocked` | `blocked` at `max_slippage` |
| pause enabled | `blocked` | `blocked` at the first check |

**14 of 14 refused with the expected status. Account 0 positions / 0 open
orders before and after.**

Two notes worth keeping:

- The first run of this matrix went to the account in the local `.env`
  (equity 100,996, `max_lot` 100), not the destination. Its "lot above
  maximum" case passed a size the destination would have refused. The probe
  now records the account and the lot rules in every evidence file, and
  derives the over-max case from the account's own spec.
- "Quote timestamp from the future" is refused, but the reason says "reading
  the broker quote took 10m" because `read_s` is `quoted_at - received_at`.
  The safety property holds; the wording names the wrong cause.

## Part B — delivery and management (8 cases, engine + broker double)

`scripts/probe_delivery_cases.py`, evidence
`docs/evidence/delivery-cases-2026-12-02T02-08-33Z.json`.

These cases depend on what happens across messages and across a process
boundary, so they cannot be decided from one evaluation. They run through the
real `ExecutionEngine` and the real `process_once` against the in-memory
broker double the engine tests use. There is no gateway in that process and
no network call.

| case | expected | observed |
|---|---|---|
| duplicate text, new message id | one order, second `not_copied` | 1 order, `not_copied` |
| reconnect gap replayed | 3 intents, then 3 duplicates | exactly that |
| broker-rejected order | `rejected`, one attempt, no position | `rejected`, 1 attempt, 0 positions |
| stop move after TP1 | stop to TP1, nothing closed, still open | stop 3910.0, 0 closed, legs 1 |
| TP3 closure | waits for the attached target, then takes over | waited, then closed |
| restart mid-trade | adopted, no second order | 1 order before and after |
| unreadable position read | no close, no write-off | 0 closed, 1 error, still open |
| orphaned position | reported once, not closed | 1 orphan, 0 closes |

**8 of 8 behaved as specified.**

## What this does and does not establish

It establishes that every case in the Gate 3 list produces its expected
ledger status and leaves no trade in an unverified state, and that no case
submits an order it should not.

It does **not** establish what the real broker would do in Part B's cases.
The rejection, the unreadable feed and the orphan are the engine's response
to a broker that behaves that way; they are not a measurement of TradeLocker
misbehaving. Part A is the half that runs against the real demo account.

Neither probe places an order. A case that needed a real fill to be meaningful
is not in this matrix — those belong to Gate 5, on the destination account,
with the risk limits already in force.
