# 32 — Should the bot reach for TP3? Measured on real 1-minute paths

**Question put to the desk:** keep all of TP1, but instead of closing there,
run to TP3 — with a breakeven stop so the worst case is a small win.

**Answer:** no. The TP3 rate the channel reports is not reachable by any policy
that protects capital. The exit policy is not where the money is being lost.
**Recommendation: leave the exit policy as it is.**

Measured 2026-12-03. Every input was fetched at the time of measurement:

| input | source | size |
|---|---|---|
| channel messages | `scripts/fetch_channel_history.py` (Telethon) | 9,575 messages, 2025-12-11 → 2026-12-03 |
| 1-minute bars | `scripts/fetch_bars.py` (TradeLocker) | 349,789 bars, 2025-12-08 → 2026-12-03 |
| replay | `scripts/measure_retrace.py` | 916 signals → 544 replayable |

No archived cohort, no stored replay artefact, and no number from `docs/15`
or `docs/16` is used anywhere below.

---

## 1. What the channel's own numbers say, and why they mislead

Fingerprint-matching the trader's announcements to his signals
(`scripts/analyse_channel_legs.py`, median match error 0.00 pips) gives:

| | reached TP1 | reached TP2 | reached TP3 |
|---|---|---|---|
| 12 months, 601 three-target calls | 79.4% | 56.7% | 36.3% |
| last 6 months | 88.5% | 70.5% | 48.4% |

A 36% TP3 rate next to a 79% TP1 rate is what makes "just hold to TP3" look
obvious. **It is not an achievable number**, and the reason is structural.

An announcement says *a price was touched at some point*. It says nothing about
what happened in between. A trade held from entry to TP3 with the original stop
is risking a full 1R the entire way, through every pullback. The moment the stop
is moved up — to TP1, or to breakeven — the trade can be taken out during a
pullback that later continues to TP3. The announcement still records TP3. Our
trade is already flat.

So the announcement rate answers "how often did price get there eventually",
which is not the question. The question is "how often does *our position* still
exist when it does". Only a bar replay can answer that.

## 2. What the bars say

Each of the 544 replayable signals was walked forward on real 1-minute bars from
its own fill, for up to 7 days. Within any bar that both touches the stop and
touches a target, the stop is assumed to fire first — the pessimistic ordering,
so these are honest bounds rather than best cases.

Four policies, same paths:

| policy | what it does |
|---|---|
| `tp1_stop` | stop moves to the TP1 price once TP1 is touched — **what runs today** |
| `be_stop` | stop moves to our fill once TP1 is touched |
| `split_be` | close half at TP1, run the other half on a breakeven stop |
| `exit_tp1` | close the whole position at TP1 |

**12 months, 544 calls, 67.6% reached TP1:**

| policy | mean R per call | TP3 given TP1 |
|---|---|---|
| `tp1_stop` (today) | **+0.007** | 6.0% |
| `be_stop` | **+0.037** | 26.6% |
| `split_be` | **0.000** | 26.6% |
| `exit_tp1` | **−0.037** | 0.0% |

**Last 6 months:**

| policy | mean R per call | TP3 given TP1 |
|---|---|---|
| `tp1_stop` (today) | −0.022 | 6.4% |
| `be_stop` | −0.011 | 27.6% |
| `split_be` | −0.035 | 27.6% |
| `exit_tp1` | −0.059 | 0.0% |

Both windows rank the four identically, which is the only reason to trust the
ordering at all.

### The single most important number

**A stop sitting at the TP1 price turns a 36% TP3 rate into 6%.**

Of 368 calls that reached TP1, only 22 also reached TP3 before the stop came
back to TP1. The stop at TP1 is a hair-trigger: gold routinely pulls back
through the level it just made. A breakeven stop gives the trade room and lifts
the same figure to 26.6% — a 4.4× improvement in reaching TP3.

That is the real cost of "keep all of TP1": it is not that the bot closes early
on a whim, it is that a stop parked exactly on the level just touched is hit by
noise almost every time.

## 3. Why the answer is still "leave it alone"

Four reasons, in order of weight.

**a. All four policies are roughly zero, and the ordering is inside the noise.**
+0.037R over 544 calls is 20R of total edge across a year, before spread. That
is not a policy difference, it is a rounding error with a story attached. Moving
a live, working bot onto it would be trading a real operational risk for a
statistical shrug.

**b. `be_stop` gives up the guarantee the operator actually asked for.**
The operator's stated requirement was "as bad as it gets we leave with our TP1
safely". `tp1_stop` delivers exactly that: once TP1 is touched the trade cannot
lose. `be_stop` does not — on a pullback it returns **0**, not TP1. It buys
+0.03R of expected value by converting a locked +0.67R into a zero. For a
capital-protection requirement, that is the wrong trade.

**c. `split_be` is the worst of both, and costs a slot.** It scores 0.000 (12m)
and −0.035 (6m) — worse than the policy it is meant to improve — because halving
the runner's TP3 payoff costs more than the banked half of TP1 earns. At
`MIRROR_FIXED_LOTS=0.02` a split means two 0.01 lots, and 0.01 cannot be split
again, so it also consumes the position allowance permanently.

**d. The measurement flatters every policy.** 372 of the 916 signals (40.6%)
were already past TP1 at the minute we would have entered. They were excluded.
Live, the bot would have entered those at market into a move already gone — the
worst entries available. So the true figures are below the table, not above it.
Spread, commission and slippage are also absent from all four columns.

## 4. Where the money actually goes

The outcomes for `tp1_stop` decompose the year cleanly:

| outcome | count | share |
|---|---|---|
| stopped after TP1 | 346 | 63.6% |
| **stopped before TP1** | **175** | **32.2%** |
| reached TP3 | 22 | 4.0% |

32.2% of calls lose a full 1R. That is −0.32R per call of drag — an order of
magnitude larger than the entire spread between the best and worst exit policy
(0.074R). **No exit rule can fix it**, because the trade is dead before the exit
rule ever applies.

The same point from the other direction: the 6% vs 26.6% TP3 gap is worth
0.03R. The 32% pre-TP1 loss rate is worth 0.32R. Work on the exit is worth a
tenth of work on the entry.

Candidates, none of them evaluated yet:

- **Reject signals already extended.** 40.6% of calls are stale on arrival.
  Entering them is choosing the worst fills in the sample.
- **Require a pullback entry** inside the published zone instead of taking
  market on the signal minute.
- **Skip high-spread windows.** Gold spread widens sharply at the roll and
  around news; 0.67R of TP1 distance is thin enough for spread to matter.

## 5. Decision

**Keep `hold_to_final` with the stop armed at TP1.** It is the second-best of
four policies, it is inside the noise of the best, and it is the only one that
delivers the capital guarantee the operator asked for. No code change.

Revisit only if the entry-side work in §4 changes the pre-TP1 loss rate enough
to make the TP3 leg matter — at a 32% pre-TP1 loss rate it cannot.

## Reproducing

```
python scripts/fetch_channel_history.py          # → data/fetched/channel_*.jsonl
python scripts/fetch_bars.py                     # → data/fetched/bars_1m.csv.gz
python scripts/analyse_channel_legs.py           # announcement reach rates
python scripts/measure_retrace.py                # 12 months
python scripts/measure_retrace.py --since 2026-06-01
```
