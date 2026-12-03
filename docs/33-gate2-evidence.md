# 33 — Gate 2 evidence: completeness and parse fidelity

Gate 2 (`docs/22`) asks whether the pipeline records this trader's signals
correctly and consistently. This records what was measured on 2026-12-03, and
what was not.

Reproduce with:

```
python scripts/audit_gate2.py
```

The audit reads the live store through PostgREST and compares it against the
channel text fetched independently by `scripts/fetch_channel_history.py`. It
does not read any archived cohort or stored replay artefact.

## What the gate asks for

| criterion | how it is checked | result |
|---|---|---|
| every market signal has a row | parser output vs ledger rows, by message id | **pass** |
| parse matches the message text | every parsed level must appear in the text | **pass** |
| quote within budget, or the refusal names why not | refusal reasons in the ledger | **pass** |
| at least five trading days | ledger coverage window | **pass** (19.7 days) |
| broker order count unchanged | — | **not applicable**, see below |

## Coverage

```
ledger rows 839  spanning message ids 18048 → 19613
coverage begins at 18800  (18048 sits below it: a leftover row, not the start)
channel messages in the same range 569
signals the parser recognises        117
  with no ledger row at all          0
  filed as 'ignored' (DROPPED)       0
  blocked or held for review        22
```

Posted 2026-11-13 13:41 → 2026-12-03 06:30, **19.7 days**, comfortably past the
five-trading-day requirement.

One caveat on reading the coverage start: the lowest id in the ledger is
**not** where coverage begins. A single row at 18048 is left over from a
history import, and taking it as the baseline makes the ~100 signals between
18048 and 18800 look dropped. They are not — the run starts at 18800 and holds
every recognised signal from there. `scripts/audit_gate2.py` derives the real
start from the longest gap-free run of ids for exactly this reason.

## Parse fidelity

```
levels checked against the message text   561
levels not present in the text            0
```

Every entry, stop and target the parser reports is a number that actually
appears in the message. A level that is not in the text was invented, and an
invented stop is worse than a refused signal because it looks like a decision.
Entries published as a range (`3861-3863`) are accepted when the parsed point
falls inside it.

This is a mechanical check, not the human spot-check `docs/22` describes. It is
stronger in one direction — it covers all 561 levels rather than a sample — and
weaker in another: it cannot tell whether the parser attached the right label
to the right number. That still needs a human reading a handful of messages
against the ledger.

## The 22 refusals, and why each is legitimate

| count | reason |
|---|---|
| 4 | entry, stop, and at least one target are required |
| 3 | quote timestamp is in the future beyond tolerance |
| 4 | message was edited after posting, first seen in edited form |
| 1 | edited signal; never amend an existing intent automatically |
| 2 | broker quote is invalid (bid > ask) |
| 1 | market signal needs a fresh broker quote |
| 1 | contract units per lot are not confirmed |
| 1 | the market already reached the first target |
| 5 | (other, each once) |

Two of these looked like symptoms rather than correct behaviour, so they were
chased:

- **`bid > ask`** — `bid=3873.46, ask=3873.28` and `bid=3857.65, ask=3857.46`.
  Both crossed by ~0.18, both on 2026-11-16/17, and **none since**. A mapping
  that swapped the sides would cross *every* quote, not two out of 561, so this
  is broker data, not our code. Correctly refused.
- **`quote timestamp is in the future`** — three, all on 2026-11-16. Also
  transient. Correctly refused.

## What this evidence does not establish

`docs/22` lists these as outside what a shadow run can show, and they remain
outside it:

- what the trader actually filled, or where his stop really sat;
- whether his published stop was ever hit;
- whether copying him would have been profitable.

The "broker order count unchanged" criterion is **not applicable any more, and
must not be claimed**. Gate 2 specified `MIRROR_EXECUTE=0`; the operator
accepted Gate 4 (`docs/30`) and the execution path now runs against the demo
account. The trades table holds 46 rows — 8 closed, 36 blocked, 1 not copied,
1 rejected — so orders were placed at the broker during this window. That is
Gate 4's subject and it is covered there, not a shadow-run proof. Quoting Gate
2 as if nothing had been sent would be false.

## Outcome attribution — two defects found and fixed

Completeness was only half the gate. A signal can be recorded perfectly and
still be measured wrongly, and two faults in the shadow matcher did exactly
that. Both were found by replaying the live rows, not by reading the code.

**The window hid a call from its own announcement.** The matcher asked the
store for candidate calls in a window expressed in *receive* stamps but
bounded by the announcement's *posted* time. A message is always received
later than it was posted, so a call and its own exit announcement, posted a
second apart, could not see each other: the call's receive stamp was after
the announcement's posted time and it fell outside the window. The channel
posts calls and their results together — on 2026-12-02 it published a call
and its TP1 announcement inside the same second, twice — so this was not a
corner case. The window is now expressed in posted time in both stores.

**One call absorbed another's exit sequence.** The trader publishes round
distances, so 60/110/160 pips is a common shape and two different calls can
carry an identical fingerprint. On an exact tie the matcher took the oldest
call, which meant an older call took a newer call's whole TP1-to-TP3 sequence
and was credited with a TP3 it may never have reached, while the newer call
never resolved at all. Calls 19558 and 19577 are exactly that case.

The engine matches an announcement only against trades that are still open,
and breaks a tie by taking the oldest of them. Shadow has to agree where the
two answer the same question, so waiting calls keep the engine's rule. The
credited tier answers a different question — it is tracking the trader's own
trade past its first target, which the copier's trade never does, because
that trade closes at TP1 — so there the most recent credited call wins.

```
before the fix   7 of 11 calls resolved
after the fix   11 of 11 calls resolved
```

Attribution was checked call by call, not just in aggregate: 19558 keeps its
own TP1 (60 pips) and no more, 19577 keeps its own TP1/TP2/TP3, 19566 takes
the 60-pip announcement, 19571 takes the 70-pip one. Two regression tests
cover both faults and fail against the old code.

`scripts/backfill_shadow_outcomes.py` re-attributed the live rows that were
lost. It uses only the live ledger — the announcement events the bot actually
stored — and leaves already-credited rows' attribution alone, because the
ledger does not retain the announcements that credited them and they cannot
be re-derived. It writes back only rows whose outcome changed.

## The scenario figures, and what they are not

Three scenario figures come out of the shadow record. Only one of them is
grounded in what happened:

| figure | what it is |
|---|---|
| `trader_exits_r` | what the trader's announced exit was worth at **our** fill and **our** risk. Real. |
| `hold_to_final_r` | what the final target *would* be worth if every call reached it. A ceiling, not an outcome. |
| `bank_tp1_breakeven_r` | half banked at the first target, the other half to the last target or out at breakeven. |

Shadow sees announcements, not the price path between them, so it cannot say
how many calls a stop on the first target would have taken out. Measured
against real bars, a stop on the first target turns the trader's 36%
final-target rate into 6% (`docs/32`). Reading `hold_to_final_r` as "the
policy earns this much" is wrong by a wide margin, and the summary now says
so in `scenario_basis` and `policy_ranking_supported`.

The banked split was also wrong: it banked a third of the first target per
target, which is not a position the bot can hold. At 0.02 lots the only
achievable split is 0.01 and 0.01, and 0.01 cannot be divided again. It is
now a half.

One independent check on the corrected attribution: the share of calls where
the trader reached his final target is **36.4%**, which agrees with the 36.3%
TP3 rate measured directly from the channel over 12 months.

## Current reading

```
calls in coverage              11
resolved                       11
past_tp1_rate                  27.3%
mean announced R               1.1066
trader exits at our fill       0.6508
capture ratio                  0.5881
decision                       keep_watching
```

The decision rule needs 40 resolved calls, and the ratio must be at or above
0.70 to call the source sound, or below 0.40 to call it a problem. At 11
calls and 58.8% the rule reads `keep_watching`, which is the correct answer
rather than a failure — the count has not been reached, and the ratio sits in
the band where the rule says to keep watching.

## Verdict

**Gate 2: pass on completeness, parse fidelity, quote handling and duration.**
Two items outstanding: the human spot-check of label-to-number assignment,
and the resolved-call count (11 of the 40 the decision rule needs).
