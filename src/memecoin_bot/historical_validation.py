"""Validate unseen replay decisions against contemporaneous evidence.

The evaluator supplies complete fold logs, before the public 200-row cap. Saved
worker records are comparison evidence only. They never enter model selection.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from .config import Settings
from .constants import MARKET_POLICY_VERSION
from .strategy import evaluate_candidate, market_policy_snapshot

Row = dict[str, object]
MarketScore = tuple[str, int | None] | None
Scorer = Callable[[Row, int], MarketScore]


@dataclass(frozen=True, slots=True)
class PaperHistory:
    """Independent recorded autonomous decisions, including every candidate per cycle."""

    settings: Settings = field(repr=False)
    decisions: tuple[Row, ...] = field(repr=False)


@dataclass(frozen=True, slots=True)
class Gate:
    reason: str | None
    checked: int = 0
    required: int = 0

    @property
    def passed(self) -> bool:
        return self.reason is None and self.checked == self.required and self.checked > 0


def validation_report(checks: dict[str, Gate]) -> dict[str, Any]:
    return {
        "validation_gates": {name: gate.passed for name, gate in checks.items()},
        "historical_validation": {
            name: {"reason": gate.reason, "checked": gate.checked, "required": gate.required}
            for name, gate in checks.items()
        },
        "historical_market_gate_parity": checks["historical_market_gate_parity"].passed,
        "paper_entry_schedule_parity": checks["paper_entry_schedule_parity"].passed,
    }


def _audit_coverage(
    slots: Sequence[int],
    observations: Sequence[Row],
    mint: str | None,
    pool: str | None,
) -> Gate:
    if not pool or not pool.strip():
        return Gate("expected_pool_missing", required=len(slots))
    times: list[int] = []
    recorded: list[Row] = []
    for row in observations:
        stamp = row.get("observed_at_us")
        if type(stamp) is int and stamp > slots[-1] * 1_000_000:
            continue
        if type(stamp) is not int or stamp <= 0 or (times and times[-1] >= stamp):
            return Gate("ambiguous_audit_timeline", required=len(slots))
        times.append(stamp)
        recorded.append(row)
    for checked, at in enumerate(slots):
        index = bisect_right(times, at * 1_000_000) - 1
        if index < 0:
            return Gate("audit_missing", checked, len(slots))
        latest = recorded[index]
        if at * 1_000_000 - times[index] > 600_000_000:
            return Gate("audit_stale", checked, len(slots))
        if latest.get("pair_address") != pool or (
            "mint" in latest and (not mint or latest["mint"] != mint)
        ):
            return Gate("audit_identity_mismatch", checked, len(slots))
        if latest.get("audit_status") != "safe":
            return Gate("audit_not_safe", checked, len(slots))
    return Gate(None, len(slots), len(slots))


def _timestamp(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.timestamp() if parsed.tzinfo is not None else None
    except (ValueError, OverflowError, OSError):
        return None


def _complete_cycle(rows: list[Row], at: int) -> bool:
    """Check the worker's ranking, common start, breakers and one-open rule."""
    ranks: dict[int, int] = {}
    mints: set[str] = set()
    opened = 0
    started: set[str] = set()
    for row in rows:
        evidence = row.get("evidence")
        if not isinstance(evidence, dict):
            return False
        rank = evidence.get("decision_cycle_rank")
        size = evidence.get("decision_cycle_size")
        start = evidence.get("decision_cycle_started_at")
        stamp = _timestamp(start)
        mint = row.get("mint")
        score = row.get("score")
        if (
            type(size) is not int
            or size != len(rows)
            or size > 100
            or type(rank) is not int
            or not 1 <= rank <= size
            or rank in ranks
            or type(score) is not int
            or not 0 <= score <= 100
            or not isinstance(mint, str)
            or not mint
            or mint in mints
            or stamp is None
            or stamp != at
            or evidence.get("decision_cycle_breakers") != []
        ):
            return False
        started.add(str(start))
        mints.add(mint)
        ranks[rank] = score
        action = row.get("action")
        if action == "paper_opened":
            position = row.get("paper_position_id")
            if row.get("verdict") != "eligible" or not isinstance(position, str) or not position:
                return False
            opened += 1
        elif (action, row.get("verdict")) not in (("rejected", "reject"), ("observed", "observe")):
            return False
    return (
        len(started) == 1
        and opened <= 1
        and all(ranks[i] >= ranks[i + 1] for i in range(1, len(rows)))
    )


def _valid_snapshot(snapshot: Row, captured: int) -> bool:
    created = snapshot.get("pair_created_at")
    if (
        snapshot.get("source") not in ("dexscreener", "geckoterminal_pool")
        or type(snapshot.get("observed_at")) is not int
        or snapshot["observed_at"] != captured
        or type(created) is not int
        or not 0 < created <= captured * 1_000
    ):
        return False
    for field_name in ("liquidity_usd", "volume_24h_usd", "price_change_24h"):
        raw = snapshot.get(field_name)
        if not isinstance(raw, str) or not raw or len(raw) > 64:
            return False
        try:
            number = Decimal(raw)
        except InvalidOperation:
            return False
        if not number.is_finite() or abs(number.adjusted()) > 100:
            return False
    return True


def _worker_checks(
    *,
    slots: Sequence[int],
    entries: dict[int, dict[str, Any]],
    mint: str,
    pool: str,
    history: PaperHistory,
    scores: dict[int, tuple[Row, MarketScore]],
    minimum_liquidity_usd: float,
    minimum_volume_24h_usd: float,
) -> tuple[Gate, Gate]:
    required = len(slots)
    settings = history.settings
    cycles: dict[str, list[Row]] = defaultdict(list)
    by_time: dict[int, Row] = {}
    invalid = Gate("invalid_or_incomplete_worker_history", required=required)
    for row in history.decisions:
        if not isinstance(row, dict):
            return invalid, invalid
        evidence = row.get("evidence")
        if not isinstance(evidence, dict):
            return invalid, invalid
        cycle = evidence.get("decision_cycle_id")
        if not isinstance(cycle, str) or not cycle.strip():
            return invalid, invalid
        cycles[cycle].append(row)
        if row.get("mint") != mint:
            continue
        tick = evidence.get("market_evaluated_at_ms")
        if type(tick) is not int or tick % 1_000 or tick // 1_000 in by_time:
            return invalid, invalid
        by_time[tick // 1_000] = row
    if set(by_time) != set(slots):
        mismatch = Gate("worker_decision_times_mismatch", required=required)
        return mismatch, mismatch

    schedule = Gate(None, required, required)
    market = Gate(None, required, required)
    for i, at in enumerate(slots):
        decision = by_time[at]
        saved = decision["evidence"]
        if not isinstance(saved, dict) or saved.get("pool") != pool:
            return invalid, invalid
        action = decision.get("action")
        if schedule.passed and (
            not _complete_cycle(cycles[saved["decision_cycle_id"]], at)
            or type(saved.get("decision_as_of")) is not int
            or saved.get("decision_as_of") != at
            or (at in entries and action != "paper_opened")
            or (at not in entries and action not in ("observed", "rejected"))
            or (at in entries and decision.get("verdict") != "eligible")
            or (at not in entries and decision.get("verdict") not in ("observe", "reject"))
        ):
            schedule = Gate("worker_cycle_or_opening_mismatch", i, required)
        if not market.passed:
            continue
        trace = scores.get(at * 1_000)
        if trace is None:
            market = Gate("missing_replay_market_score", i, required)
            continue
        snapshot, score = trace
        inputs = saved.get("market_gate_inputs")
        policy = saved.get("market_policy")
        captured = snapshot.get("captured_at")
        if (
            type(saved.get("market_policy_version")) is not int
            or saved["market_policy_version"] != MARKET_POLICY_VERSION
            or not isinstance(policy, dict)
            or any(type(value) is not int for value in policy.values())
            or policy != market_policy_snapshot(settings)
            or not 1 <= settings.strategy_min_score <= 100
            or settings.strategy_min_liquidity_usd != minimum_liquidity_usd
            or settings.strategy_min_volume_24h_usd != minimum_volume_24h_usd
            or not isinstance(inputs, dict)
            or inputs.get("mint") != mint
            or inputs.get("audit_status") != "safe"
            or "narrative_signal" not in inputs
            or snapshot.get("pool") != pool
            or snapshot.get("mint", mint) != mint
            or type(captured) is not int
            or not 0 < at - captured <= 180
            or not _valid_snapshot(snapshot, captured)
            or type(saved.get("market_captured_at")) is not int
            or saved.get("market_captured_at") != captured
            or any(
                inputs.get(key) != snapshot.get(key)
                for key in (
                    "liquidity_usd",
                    "volume_24h_usd",
                    "price_change_24h",
                    "pair_created_at",
                )
            )
        ):
            market = Gate("worker_market_policy_or_input_mismatch", i, required)
            continue
        narrative = inputs.get("narrative_signal")
        if narrative is not None and (
            not isinstance(narrative, dict)
            or any(
                (stamp := _timestamp(narrative.get(key))) is None or stamp > at
                for key in ("updated_at", "latest_mention_at")
            )
        ):
            market = Gate("unverified_narrative_time", i, required)
            continue
        replayed = evaluate_candidate(inputs, settings, now_ms=at * 1_000)
        if (
            score != (replayed.verdict, replayed.score)
            or type(saved.get("market_gate_score")) is not int
            or saved["market_gate_score"] != replayed.score
            or saved.get("market_gate_verdict") != replayed.verdict
            or saved.get("market_gate_reasons") != replayed.evidence["market_gate_reasons"]
            or (at in entries and entries[at].get("market_score") != replayed.score)
        ):
            market = Gate("worker_market_result_mismatch", i, required)
    return market, schedule


def historical_checks(
    *,
    folds: Sequence[dict[str, Any]],
    slots: Sequence[int],
    audits: Sequence[Row],
    expected_mint: str | None,
    expected_pool: str | None,
    history: PaperHistory | None,
    scores: dict[int, tuple[Row, MarketScore]],
    snapshots: Sequence[Row],
    minimum_liquidity_usd: float,
    minimum_volume_24h_usd: float,
    missing_coverage: str | None,
) -> dict[str, Gate]:
    """Cover every in-scope unseen slot. A matching trade subset is insufficient."""
    positions = [
        row for fold in folds for key in ("trade_log", "censored_log") for row in fold[key]
    ]
    entries = {row["decision_at"]: row for row in positions}
    required = len(slots)
    problem = missing_coverage
    if not problem:
        if not slots or not positions:
            problem = "no_out_of_sample_entries"
        elif (
            len(entries) != len(positions)
            or len(slots) != len(set(slots))
            or not set(entries).issubset(slots)
            or any(row["decision_at"] != row["entry_at"] for row in positions)
            or any(
                fold.get("trades") != len(fold["trade_log"])
                or fold.get("censored_trades") != len(fold["censored_log"])
                for fold in folds
            )
        ):
            problem = "incomplete_or_ambiguous_entry_log"
    audit = (
        Gate(problem, required=required)
        if problem
        else _audit_coverage(slots, audits, expected_mint, expected_pool)
    )
    if not audit.passed:
        market = schedule = Gate(problem or "audit_coverage_incomplete", required=required)
    elif not expected_mint or not expected_mint.strip() or not expected_pool or not history:
        market = schedule = Gate("scoped_worker_history_missing", required=required)
    elif sum(fold["entry_decisions_in_window"] for fold in folds) != required:
        market = schedule = Gate("not_every_window_slot_replayed", required=required)
    else:
        market, schedule = _worker_checks(
            slots=slots,
            entries=entries,
            mint=expected_mint,
            pool=expected_pool,
            history=history,
            scores=scores,
            minimum_liquidity_usd=minimum_liquidity_usd,
            minimum_volume_24h_usd=minimum_volume_24h_usd,
        )
        stamps: set[int] = set()
        for snapshot in snapshots:
            captured = snapshot.get("captured_at")
            if type(captured) is not int or captured in stamps:
                market = Gate("ambiguous_market_timeline", required=required)
                break
            if captured <= slots[-1]:
                stamps.add(captured)
    # A single instrument's folds are repeated observations, never independent
    # members of the sampled launch population. Paper cycles are not a census.
    instruments = {expected_mint} if expected_mint and folds else set()
    universe = Gate(
        "single_candidate_no_prospective_population" if folds else "no_replayed_population",
        len(instruments),
        2,
    )
    # The current engine records a candle proxy, not the sequence of route
    # quotes, poll times and actual fills needed to establish execution parity.
    models = {fold.get("exit_execution_model") for fold in folds}
    if not positions:
        exit_reason = "no_replayed_positions"
    elif any(fold["censored_trades"] for fold in folds):
        exit_reason = "censored_positions"
    elif models == {"closed_candle_poll_next_open_proxy"}:
        exit_reason = "candle_proxy_lacks_paper_quotes_and_fills"
    else:
        exit_reason = "unverified_exit_execution_model"
    return {
        "unbiased_multi_token_universe": universe,
        "point_in_time_safety_audit": audit,
        "paper_exit_model_parity": Gate(exit_reason, required=len(positions)),
        "historical_market_gate_parity": market,
        "paper_entry_schedule_parity": schedule,
    }
