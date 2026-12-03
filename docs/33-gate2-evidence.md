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

## Verdict

**Gate 2: pass on completeness, parse fidelity, quote handling and duration.**
One item outstanding: the human spot-check of label-to-number assignment.
