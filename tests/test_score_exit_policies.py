"""The exit-policy comparison must not flatter any policy, and must not flip a sign.

``scripts/score_exit_policies.py`` is the evidence behind the exit policy the
bot runs, so the arithmetic in it is tested rather than trusted. Two faults are
specifically guarded:

* **A stopped-out trade must score negative.** The same sign error was made once
  in ``scripts/compare_exit_policies.py`` and it reversed a decision. A policy
  that scores a loss as a win will always look best.
* **A policy must not be credited with a level the call never reached.** The
  shadow observer sees announcements, never the ticks between them, so every
  score is "where this policy would have left" - never "where it might have
  gone".
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from score_exit_policies import r_from, score  # noqa: E402

#: A short filled at 3780.8 with the channel's stop at 3790: 9.2 points of risk.
FILL = 3780.8
STOP = 3790.0
RISK = abs(FILL - STOP)
TARGETS = [3775.0, 3770.0, 3765.0]


def r_values() -> list[float]:
    return [r_from(FILL, target, "sell", RISK) for target in TARGETS]


def test_reward_is_measured_from_our_fill_not_the_published_entry():
    # 3780.8 -> 3775.0 is 5.8 points on a 9.2-point risk.
    assert r_values()[0] == (FILL - 3775.0) / RISK


def test_a_call_that_never_reached_its_first_target_loses_one_r_everywhere():
    result = score(0, r_values(), len(TARGETS))
    assert set(result.values()) == {-1.0}


def test_a_call_that_reached_only_tp1_is_flat_under_the_holding_policies():
    """The fault this policy change fixes: TP1 in the money, finished at zero."""
    result = score(1, r_values(), len(TARGETS))
    assert result["hold_to_final"] == 0.0
    assert result["trail_to_target"] == 0.0
    # Taking the first target outright is worth the first target.
    assert result["tp_at_tp1"] == r_values()[0]
    assert result["copy_his_exits"] == r_values()[0]


def test_trailing_onto_tp2_is_worth_tp2_when_the_call_stops_there():
    result = score(2, r_values(), len(TARGETS))
    assert result["hold_to_final"] == 0.0, "the old policy gave this back"
    assert result["trail_to_target"] == r_values()[1]
    assert result["lock_tp1_at_tp2"] == r_values()[0]
    assert result["copy_his_exits"] == r_values()[1]


def test_reaching_the_final_target_pays_the_final_target_under_a_hold():
    result = score(3, r_values(), len(TARGETS))
    assert result["hold_to_final"] == r_values()[2]
    assert result["trail_to_target"] == r_values()[2]
    assert result["lock_tp1_at_tp2"] == r_values()[2]


def test_a_call_that_reached_tp2_is_worth_more_than_one_that_did_not():
    """The property the whole comparison rests on. If this inverts, so does the
    ranking, and the bot runs the wrong policy."""
    tp2 = score(2, r_values(), len(TARGETS))["trail_to_target"]
    tp1 = score(1, r_values(), len(TARGETS))["trail_to_target"]
    assert tp2 > tp1


def test_a_fill_past_the_first_target_is_scored_as_a_loss_not_a_win():
    """Nine of the thirty-four resolved calls filled past TP1.

    Closing a share of the position at a target that is already behind the fill
    is a loss, and it must read as one - this is why the policies that take a
    partial at TP1 scored worse, not better.
    """
    late_fill = 3772.0          # already past TP1 (3775) and TP2 (3770)
    rs = [r_from(late_fill, target, "sell", abs(late_fill - STOP))
          for target in TARGETS]
    result = score(1, rs, len(TARGETS))
    assert result["copy_his_exits"] < 0
    assert result["tp_at_tp1"] < 0
    # Holding pays nothing rather than a loss, because the stop is at breakeven.
    assert result["hold_to_final"] == 0.0
