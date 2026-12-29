from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from memecoin_bot.config import Settings
from memecoin_bot.evaluation import run_walk_forward_evaluation
from memecoin_bot.historical_validation import PaperHistory
from memecoin_bot.strategy import evaluate_candidate
from memecoin_bot.strategy_lab import Candle, StrategyLabError

START = 1_700_000_040
AT = START + 25 * 60


def _case() -> dict[str, Any]:
    candles = [
        Candle(
            opened_at=START + i * 60,
            open=1 + i * 0.02,
            high=1.03 + i * 0.02,
            low=0.99 + i * 0.02,
            close=1.01 + i * 0.02,
            volume_delta_usd=100 + i * 50,
            liquidity_usd=50_000,
            samples=1,
            source="geckoterminal_pool_trades",
            first_fetched_at=START + (i + 1) * 60 + 1,
            first_observed_values_at=START + (i + 1) * 60 + 1,
        )
        for i in range(36)
    ]
    settings = Settings(
        rpc_url="https://rpc.example.test",
        keypair_path=None,
        jupiter_api_key=None,
        live_trading_enabled=False,
        max_trade_lamports=50_000_000,
        max_daily_lamports=100_000_000,
        max_slippage_bps=300,
        max_price_impact_bps=500,
        max_top10_concentration_bps=7_000,
        max_priority_fee_lamports=1_000_000,
        confirmation_timeout_seconds=45,
        allow_token_2022=False,
        state_path=Path("unused"),
    )
    snapshot: dict[str, object] = {
        "mint": "mint",
        "captured_at": AT - 1,
        "observed_at": AT - 1,
        "source": "dexscreener",
        "pool": "pool",
        "volume_24h_usd": "100000",
        "liquidity_usd": "50000",
        "price_change_24h": "10",
        "pair_created_at": (START - 3600) * 1000,
    }
    worker = evaluate_candidate(
        {**snapshot, "pair_address": "pool", "audit_status": "safe"},
        settings,
        now_ms=AT * 1_000,
    )
    decision: dict[str, object] = {
        "mint": "mint",
        "action": "paper_opened",
        "score": worker.score,
        "paper_position_id": "position",
        "verdict": worker.verdict,
        "evidence": {
            **worker.evidence,
            "decision_as_of": AT,
            "market_captured_at": AT - 1,
            "decision_cycle_id": "cycle",
            "decision_cycle_started_at": datetime.fromtimestamp(AT, UTC).isoformat(),
            "decision_cycle_rank": 1,
            "decision_cycle_size": 1,
            "decision_cycle_breakers": [],
        },
    }
    return {
        "candles": candles,
        "minimum_liquidity_usd": settings.strategy_min_liquidity_usd,
        "tp_levels_bps": (10_000,),
        "tp_sell_bps": (10_000,),
        "stop_loss_bps": 3500,
        "execution_cost_bps": 100,
        "max_hold_seconds": 60,
        "entry_windows": ((AT, AT + 60),),
        "expected_mint": "mint",
        "expected_pool": "pool",
        "audit_observations": [
            {
                "observed_at_us": (AT - 2) * 1_000_000,
                "audit_status": "safe",
                "pair_address": "pool",
                "mint": "mint",
            }
        ],
        "market_snapshots": [snapshot],
        "minimum_volume_24h_usd": settings.strategy_min_volume_24h_usd,
        "market_score_replayer": lambda _snapshot, _ms: (worker.verdict, worker.score),
        "paper_history": PaperHistory(settings, (decision,)),
    }


def test_unseen_worker_evidence_is_compared_with_real_replay() -> None:
    result = run_walk_forward_evaluation(**_case())
    assert result["trades"] == 1
    gates = result["validation_gates"]
    assert gates["point_in_time_safety_audit"]
    assert gates["historical_market_gate_parity"] and result["historical_market_gate_parity"]
    assert gates["paper_entry_schedule_parity"] and result["paper_entry_schedule_parity"]
    checks = result["historical_validation"]
    assert not gates["paper_exit_model_parity"] and result["paper_exit_rule_parity"]
    assert (
        checks["paper_exit_model_parity"]["reason"] == "candle_proxy_lacks_paper_quotes_and_fills"
    )
    assert not gates["unbiased_multi_token_universe"]
    assert checks["unbiased_multi_token_universe"]["checked"] == 1
    assert not result["promotion_ready"]


@pytest.mark.parametrize(
    "mutation",
    [
        {"mint": "another"},
        {"pair_address": "wrong"},
        {"observed_at_us": AT * 1_000_000 + 1},
        {"observed_at_us": (AT - 600) * 1_000_000 - 1},
        {"audit_status": "blocked"},
    ],
)
def test_invalid_audit_cannot_support_parity(mutation: dict[str, object]) -> None:
    case = _case()
    case["audit_observations"][0].update(mutation)
    result = run_walk_forward_evaluation(**case)
    assert not result["validation_gates"]["point_in_time_safety_audit"]
    assert not result["historical_market_gate_parity"]
    assert not result["paper_entry_schedule_parity"]


def test_newer_unsafe_audit_blocks_and_future_audit_cannot_repair_it() -> None:
    case = _case()
    safe = case["audit_observations"][0]
    case["audit_observations"] += [
        {**safe, "observed_at_us": AT * 1_000_000 - 1, "audit_status": "error"},
        {**safe, "observed_at_us": AT * 1_000_000 + 1},
    ]
    result = run_walk_forward_evaluation(**case)
    assert result["trades"] == 0
    assert not result["validation_gates"]["point_in_time_safety_audit"]


def test_duplicate_timestamps_are_not_proof_of_safety() -> None:
    case = _case()
    case["audit_observations"] *= 2
    result = run_walk_forward_evaluation(**case)
    assert result["trades"] == 1
    assert not result["validation_gates"]["point_in_time_safety_audit"]


@pytest.mark.parametrize(
    "mutation",
    [
        {"decision_cycle_rank": False},
        {"decision_cycle_size": 2},
        {"decision_cycle_breakers": ["paused"]},
        {"decision_as_of": AT + 1},
        {"market_evaluated_at_ms": AT * 1_000 + 1},
        {"pool": "other"},
    ],
)
def test_cycle_coverage_requires_exact_worker_timing_and_scope(mutation: dict[str, object]) -> None:
    case = _case()
    case["paper_history"].decisions[0]["evidence"].update(mutation)
    result = run_walk_forward_evaluation(**case)
    assert not result["paper_entry_schedule_parity"]
    assert not result["validation_gates"]["paper_entry_schedule_parity"]


@pytest.mark.parametrize(
    "mutation",
    [
        {"market_gate_score": 100},
        {"market_gate_verdict": "observe"},
        {"market_policy_version": True},
        {"market_policy": {}},
        {"market_captured_at": AT + 1},
    ],
)
def test_market_gate_is_recomputed_not_trusted(mutation: dict[str, object]) -> None:
    case = _case()
    case["paper_history"].decisions[0]["evidence"].update(mutation)
    result = run_walk_forward_evaluation(**case)
    assert not result["historical_market_gate_parity"]
    assert not result["validation_gates"]["historical_market_gate_parity"]


def test_bad_scorer_is_detected_independently() -> None:
    case = _case()
    case["market_score_replayer"] = lambda _snapshot, _ms: ("eligible", 100)
    result = run_walk_forward_evaluation(**case)
    assert not result["historical_market_gate_parity"]


@pytest.mark.parametrize(
    "mutation",
    [
        {"source": "legacy_unknown"},
        {"observed_at": AT + 1},
        {"mint": "other"},
        {"pair_created_at": AT * 1_000 + 1},
        {"price_change_24h": "NaN"},
    ],
)
def test_market_rejects_unverified_inputs_even_with_matching_worker(
    mutation: dict[str, object],
) -> None:
    case = _case()
    case["market_snapshots"][0].update(mutation)
    case["paper_history"].decisions[0]["evidence"]["market_gate_inputs"].update(mutation)
    result = run_walk_forward_evaluation(**case)
    assert not result["historical_market_gate_parity"]


def test_ambiguous_market_timeline_fails_closed() -> None:
    case = _case()
    case["market_snapshots"] *= 2
    result = run_walk_forward_evaluation(**case)
    assert not result["historical_market_gate_parity"]


def test_matching_cycle_time_without_worker_open_is_not_entry_parity() -> None:
    case = _case()
    recorded = case["paper_history"].decisions[0]
    recorded.update(action="observed", verdict="observe", paper_position_id=None)
    result = run_walk_forward_evaluation(**case)
    assert result["trades"] == 1
    assert not result["paper_entry_schedule_parity"]


def test_other_candidates_in_a_cycle_cannot_certify_a_replayed_population() -> None:
    case = _case()
    history = case["paper_history"]
    recorded = history.decisions[0]
    recorded["evidence"]["decision_cycle_size"] = 2
    other = {
        **recorded,
        "mint": "other",
        "score": 0,
        "verdict": "reject",
        "action": "rejected",
        "paper_position_id": None,
        "evidence": {**recorded["evidence"], "decision_cycle_rank": 2},
    }
    case["paper_history"] = replace(history, decisions=(recorded, other))
    result = run_walk_forward_evaluation(**case)
    assert result["paper_entry_schedule_parity"]
    assert not result["validation_gates"]["unbiased_multi_token_universe"]
    other["evidence"]["decision_cycle_rank"] = 1
    invalid = run_walk_forward_evaluation(**case)
    assert not invalid["paper_entry_schedule_parity"]


def test_unrelated_future_narrative_does_not_establish_market_parity() -> None:
    case = _case()
    inputs = case["paper_history"].decisions[0]["evidence"]["market_gate_inputs"]
    inputs["narrative_signal"] = {
        "updated_at": datetime.fromtimestamp(AT + 1, UTC).isoformat(),
        "latest_mention_at": datetime.fromtimestamp(AT - 10, UTC).isoformat(),
    }
    result = run_walk_forward_evaluation(**case)
    assert not result["historical_market_gate_parity"]


def test_later_audit_cannot_change_a_verified_past_entry() -> None:
    case = _case()
    case["audit_observations"].append(
        {
            **case["audit_observations"][0],
            "observed_at_us": AT * 1_000_000 + 1,
            "audit_status": "blocked",
        }
    )
    result = run_walk_forward_evaluation(**case)
    assert result["validation_gates"]["point_in_time_safety_audit"]


def test_a_scoring_callback_and_matching_pool_do_not_substitute_for_worker_history() -> None:
    case = _case()
    del case["paper_history"]
    result = run_walk_forward_evaluation(**case)
    assert result["validation_gates"]["point_in_time_safety_audit"]
    assert not result["historical_market_gate_parity"]
    assert not result["paper_entry_schedule_parity"]


def test_excluding_a_missing_worker_slot_is_not_allowed() -> None:
    case = _case()
    case["entry_windows"] = ((AT - 60, AT + 60),)
    result = run_walk_forward_evaluation(**case)
    assert not result["historical_market_gate_parity"]
    assert not result["paper_entry_schedule_parity"]


def test_censored_entries_are_included_in_the_denominator() -> None:
    case = _case()
    case["max_hold_seconds"] = 86_400
    result = run_walk_forward_evaluation(**case)
    assert result["out_of_sample"]["censored_trades"] == 1
    assert (
        result["historical_validation"]["paper_exit_model_parity"]["reason"] == "censored_positions"
    )
    assert result["historical_validation"]["point_in_time_safety_audit"]["checked"] == 1
    assert not result["promotion_ready"]


def test_no_lookahead_or_partial_timeline() -> None:
    case = _case()
    candles = case["candles"]
    candles[-1] = replace(candles[-1], opened_at=candles[-1].opened_at + 60)
    result = run_walk_forward_evaluation(**case)
    assert not result["validation_gates"]["point_in_time_safety_audit"]
    candles[-1] = candles[-2]
    with pytest.raises(StrategyLabError, match="chronologically"):
        run_walk_forward_evaluation(**case)


def test_no_history_cannot_pass_by_default() -> None:
    case = _case()
    case["candles"] = case["candles"][:10]
    result = run_walk_forward_evaluation(**case)
    assert len(result["historical_validation"]) == 5
    assert not any(result["validation_gates"].values())
