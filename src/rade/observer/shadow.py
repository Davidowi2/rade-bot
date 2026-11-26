"""Phase 4: measure whether copying this trader works, without stopping the copier.

The shadow observer runs beside the live listener. It never sends an order: it
records, on each mirrored call, the fill the quote would have given us, the
drift from the trader's published entry, and - once his target-hit announcement
arrives - what three different exit policies would have made. That answers the
question the archive cannot: when we copy him live, do we actually capture his
edge or lose it to late entries and invented exits?

Everything is stored on the existing event row, so a call that was never
executed is still measured.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from rade.observer.mirror_pipeline import (
    PIPS_PER_POINT,
    STATUS_EXIT_ANNOUNCEMENT,
    STATUS_PAPER_INTENT,
    MessageEnvelope,
    PipelineResult,
    as_utc,
)

#: How far back an announcement may match a call. The trader sometimes posts
#: results hours later; beyond a fortnight a pip fingerprint is not evidence.
SHADOW_MATCH_WINDOW_DAYS = 14

#: The decision rule agreed before the measurement, so it cannot be moved after
#: seeing the result. At 40+ resolved calls, 70% of his is a live candidate,
#: below 40% means the source is the problem.
DECISION_MIN_CALLS = 40
DECISION_GO_LIVE = 0.70
DECISION_SOURCE_PROBLEM = 0.40


def _ordered_targets(side: str, targets: list[float]) -> list[float]:
    values = sorted(float(item) for item in targets if float(item) > 0)
    return list(reversed(values)) if side == "sell" else values


def _r_for(price: float, fill: float, side: str, risk_points: float) -> float:
    if risk_points <= 0:
        return 0.0
    direction = 1.0 if side == "buy" else -1.0
    return (float(price) - float(fill)) * direction / float(risk_points)


class ShadowObserver:
    """Observe calls and exit announcements; persist a shadow record per call."""

    def __init__(self, ledger: Any, *, log: Any = None,
                 tolerance_pips: float = 2.0):
        self.ledger = ledger
        self.log = log or (lambda line: None)
        self.tolerance_pips = max(0.0, float(tolerance_pips))

    def observe(self, result: PipelineResult, message: MessageEnvelope) -> dict | None:
        """Record one event. Returns the shadow record when one was written."""
        if result.status == STATUS_PAPER_INTENT:
            return self._record_call(result, message)
        if result.status == STATUS_EXIT_ANNOUNCEMENT:
            return self._record_exit(result, message)
        return None

    def _record_call(self, result: PipelineResult,
                     message: MessageEnvelope) -> dict | None:
        signal = result.signal or {}
        intent = result.order_intent or {}
        try:
            published = float(signal["published_entry"])
            stop = float(signal["stop_loss"])
            side = str(signal["side"])
            targets = [float(item) for item in signal["take_profits"]]
            # The quote the pipeline actually used is the honest fill estimate.
            fill = float(intent.get("effective_entry_for_sizing") or published)
        except (KeyError, TypeError, ValueError):
            return None
        if published <= 0 or stop <= 0 or not targets:
            return None

        ordered = _ordered_targets(side, targets)
        # Positive means the market had already moved against us by the time
        # our market order would have reached the broker.
        drift = (fill - published) if side == "buy" else (published - fill)
        first_target_distance = abs(ordered[0] - published)
        payload = {
            "message_id": int(message.message_id),
            "posted_at": as_utc(message.posted_at).isoformat(),
            "side": side,
            "published_entry": published,
            "stop": stop,
            "targets": ordered,
            "our_fill": fill,
            "adverse_drift_points": round(drift, 4),
            "past_tp1": bool(drift >= first_target_distance),
            "leg_pips": [round(abs(target - published) * PIPS_PER_POINT, 2)
                         for target in ordered],
            "risk_points": abs(stop - fill),
            "resolved": False,
            "scenarios": {},
        }
        try:
            self.ledger.save_shadow(result.event_key, payload)
        except Exception as exc:
            self.log(f"shadow record failed for id={message.message_id}: "
                     f"{type(exc).__name__}: {exc}")
            return None
        return payload

    def _record_exit(self, result: PipelineResult,
                     message: MessageEnvelope) -> dict | None:
        signal = result.signal or {}
        legs = [int(item) for item in (signal.get("legs") or [])]
        pips = float(signal.get("pips") or 0.0)
        if not legs or pips <= 0:
            return None
        try:
            now = as_utc(message.posted_at)
            rows = self.ledger.shadow_rows(
                since=now - timedelta(days=SHADOW_MATCH_WINDOW_DAYS), until=now)
        except Exception as exc:
            self.log(f"shadow announcement lookup failed: {type(exc).__name__}: {exc}")
            return None

        best: tuple[float, str, dict[str, Any], dict[str, Any]] | None = None
        for row in rows:
            shadow = row.get("shadow") or {}
            if not shadow.get("targets"):
                continue
            last = max(legs)
            leg_pips = shadow.get("leg_pips") or []
            if last > len(leg_pips):
                continue
            difference = abs(float(leg_pips[last - 1]) - pips)
            if difference > self.tolerance_pips:
                continue
            posted = shadow.get("posted_at") or ""
            try:
                posted_at = as_utc(datetime.fromisoformat(posted))
            except (TypeError, ValueError):
                posted_at = now
            if posted_at > now + timedelta(seconds=30):
                continue
            # An unresolved call is resolved by its first announcement. An
            # already-resolved call is only touched by a HIGHER leg: the trader
            # announcing TP2 after TP1 says his trade ran further, which is
            # exactly what "his exit policy" must measure. A lower or equal leg
            # on a resolved call is a repeat and is ignored.
            if shadow.get("resolved") and last <= int(shadow.get("announced_leg") or 0):
                continue
            if best is None or (difference, -(now - posted_at).total_seconds()) < best[0]:
                best = ((difference, -(now - posted_at).total_seconds()),
                        str(row.get("event_key")), shadow, row)

        if best is None:
            return None
        _, event_key, shadow, row = best
        updated = self._resolve(shadow, legs, pips)
        try:
            self.ledger.save_shadow(event_key, updated)
        except Exception as exc:
            self.log(f"shadow outcome failed for id={message.message_id}: "
                     f"{type(exc).__name__}: {exc}")
            return None
        self.log(f"shadow id={row.get('message_id')}: matched TP{max(legs)} "
                 f"at {pips:g} pips")
        return updated

    @staticmethod
    def _resolve(shadow: dict[str, Any], legs: list[int], pips: float) -> dict[str, Any]:
        updated = dict(shadow)
        targets = [float(item) for item in shadow["targets"]]
        fill = float(shadow["our_fill"])
        side = str(shadow["side"])
        risk = float(shadow["risk_points"])
        published = float(shadow["published_entry"])
        stop = float(shadow["stop"])
        last = max(legs) if max(legs) <= len(targets) else len(targets)

        announced_target = targets[last - 1]
        trader_r = _r_for(announced_target, fill, side, risk)
        # Current policy holds everything until the broker's final target.
        hold_r = _r_for(targets[-1], fill, side, risk)
        # Bank the first target's share, then take the rest off at breakeven.
        share = 1.0 / len(targets)
        tp1_r = share * _r_for(targets[0], fill, side, risk)
        announced_r = (pips / PIPS_PER_POINT) / abs(stop - published) if stop != published else 0.0

        updated.update({
            "resolved": True,
            # The first announcement fixes which target hit first; a later,
            # higher announcement upgrades the outcome without rewriting it.
            "first_leg": updated.get("first_leg", min(legs)),
            "announced_leg": last,
            "announced_pips": pips,
            "announced_r": round(announced_r, 4),
            "scenarios": {
                # (a) what the engine does now: hold everything for the broker's
                # final target - the policy's intended outcome, not a path
                # simulation of the stops in between
                "hold_to_final_r": round(hold_r, 4),
                # (b) what copying his announced exits would have made
                "trader_exits_r": round(trader_r, 4),
                # (c) bank the first target, move the rest to breakeven
                "bank_tp1_breakeven_r": round(tp1_r, 4),
            },
        })
        return updated


def shadow_summary(ledger: Any, *, days: int = 7,
                   now: datetime | None = None) -> dict[str, Any]:
    """A week of measured calls, and the decision the pre-agreed rule gives."""
    end = as_utc(now or datetime.now(timezone.utc))
    start = end - timedelta(days=max(1, int(days)))
    try:
        rows = ledger.shadow_rows(since=start, until=end)
    except Exception as exc:
        return {"readable": False, "error": f"{type(exc).__name__}: {exc}",
                "calls": 0, "resolved": 0}

    records = [row.get("shadow") or {} for row in rows]
    resolved = [item for item in records if item.get("resolved")]
    drifts = [float(item.get("adverse_drift_points") or 0.0) for item in records]

    def mean(values: list[float]) -> float:
        return round(sum(values) / len(values), 4) if values else 0.0

    def scenario(name: str) -> float:
        return mean([float((item.get("scenarios") or {}).get(name) or 0.0)
                     for item in resolved])

    ours = scenario("trader_exits_r")
    theirs = mean([float(item.get("announced_r") or 0.0) for item in resolved])
    ratio = round(ours / theirs, 4) if theirs > 0 else 0.0
    if len(resolved) >= DECISION_MIN_CALLS:
        verdict = ("go_live_candidate" if ratio >= DECISION_GO_LIVE
                   else "source_problem" if ratio < DECISION_SOURCE_PROBLEM
                   else "keep_watching")
    else:
        verdict = "keep_watching"

    return {
        "readable": True,
        "days": int(days),
        "calls": len(records),
        "resolved": len(resolved),
        "past_tp1_rate": round(sum(1 for item in records if item.get("past_tp1"))
                               / len(records), 4) if records else 0.0,
        "mean_adverse_drift_points": mean(drifts),
        "mean_announced_r": theirs,
        "hold_to_final_r": scenario("hold_to_final_r"),
        "trader_exits_r": ours,
        "bank_tp1_breakeven_r": scenario("bank_tp1_breakeven_r"),
        "capture_ratio": ratio,
        "decision": verdict,
        "decision_rule": {
            "min_resolved_calls": DECISION_MIN_CALLS,
            "go_live_at_or_above": DECISION_GO_LIVE,
            "source_problem_below": DECISION_SOURCE_PROBLEM,
        },
    }
