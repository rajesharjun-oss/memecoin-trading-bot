"""Matched paper entries with a predeclared, stricter 15-minute confirmation rule."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

from .config import Settings
from .constants import LIVE_EXECUTION_LOCKED, MARKET_POLICY_VERSION
from .forward_performance import _metrics, has_signal_evidence, summarize_forward_paper
from .journal import TradeJournal
from .paper_simulation import PAPER_SIMULATION_REASONS

# Scan the existing covering index for timestamps. Materialize only matching
# integer IDs, then stream the evidence in insertion order without sorting blobs.
_DECISION_WINDOW_SQL = """
    SELECT decision_id, created_at, mint, verdict, action, paper_position_id, evidence_json
    FROM strategy_decisions
    WHERE rowid IN (SELECT rowid FROM strategy_decisions WHERE created_at >= ? AND created_at < ?)
    ORDER BY rowid
"""


def _simulation_failure(action: str) -> str:
    _, _, detail = action.partition(":")
    error_type, _, reason = detail.partition(":")
    if error_type == "TransactionError" and reason in PAPER_SIMULATION_REASONS:
        return reason
    if error_type == "PaperExecutionError" and reason in {
        "below_exit_fees",
        "stale_route",
        "slippage_limit",
        "price_impact_limit",
        "modeled_slippage_limit",
        "entry_liquidity_unavailable",
        "sol_usd_reference_unavailable",
        "liquidity_share_limit",
        "zero_output",
        "execution_model_rejected",
    }:
        return reason
    if error_type in {
        "PaperExecutionError",
        "PaperTradingError",
        "RiskRejectedError",
        "JupiterError",
        "RpcError",
        "TransactionError",
    }:
        return error_type
    return "unspecified"


def _confirmed_15m(evidence: dict[str, Any], at: datetime) -> bool:
    signals = evidence.get("candle_signals")
    latest = evidence.get("latest_closed_candle_at")
    signal = signals.get("15m") if isinstance(signals, dict) else None
    opened = latest.get("15m") if isinstance(latest, dict) else None
    as_of = evidence.get("decision_as_of")
    return (
        isinstance(signal, dict)
        and signal.get("status") == "ready"
        and signal.get("confirmed") is True
        and type(opened) is int
        and type(as_of) is int
        and opened + 900 <= as_of <= opened + 2700
        and as_of <= at.timestamp()
    )


def compare_paper_strategies(
    settings: Settings, *, hours: int = 24, end: datetime | None = None
) -> dict[str, Any]:
    """Attribute actual fills on the same opportunities. Skipped capital stays idle."""
    if not LIVE_EXECUTION_LOCKED or settings.live_trading_enabled:
        raise ValueError("Comparison requires locked paper mode")
    now = datetime.now(UTC)
    end = now.replace(minute=0, second=0, microsecond=0) if end is None else end
    if end.tzinfo is None or not 1 <= hours <= 168:
        raise ValueError("Use an offset-aware end time and 1 to 168 hours")
    end = end.astimezone(UTC)
    if end > now or end.minute or end.second or end.microsecond:
        raise ValueError("The window must end on a completed UTC hour")
    if not settings.state_path.is_file():
        raise ValueError("Paper journal is unavailable")
    start = end - timedelta(hours=hours)
    counts: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    market_verdicts: Counter[str] = Counter()
    entry_actions: Counter[str] = Counter()
    simulation_failures: Counter[str] = Counter()
    mints: set[str] = set()
    cycles: set[str] = set()
    observed_hours: set[str] = set()
    positions: dict[str, bool] = {}
    digest = hashlib.sha256()
    baseline: list[dict[str, Any]] = []
    alternative: list[dict[str, Any]] = []
    with TradeJournal(settings.state_path, readonly=True) as journal:
        # Pin decisions, revalidations, marks and closes to one SQLite read snapshot.
        connection = journal._connection
        connection.execute("BEGIN")
        campaign = journal.runtime_state("paper_campaign") or {}
        interrupted = campaign.get("status") == "interrupted"
        campaign_start = None
        if campaign.get("mode") == "forward_paper_only":
            try:
                campaign_start = datetime.fromisoformat(str(campaign.get("started_at")))
            except ValueError:
                raise ValueError("Cannot verify the paper campaign start") from None
            if campaign_start.tzinfo is None:
                raise ValueError("Cannot verify the paper campaign start")
        rows = connection.execute(_DECISION_WINDOW_SQL, (start.isoformat(), end.isoformat()))
        for decision_id, saved, mint, verdict, action, pid, raw in rows:
            try:
                evidence = json.loads(raw)
            except (TypeError, ValueError):
                evidence = None
            cycle = evidence.get("decision_cycle_id") if isinstance(evidence, dict) else None
            if not isinstance(evidence, dict) or not isinstance(cycle, str) or not cycle:
                counts["outside_autonomous_cycle"] += 1
                continue
            if evidence.get("market_policy_version") != MARKET_POLICY_VERSION:
                counts["other_policy"] += 1
                continue
            if campaign_start and datetime.fromisoformat(saved) < campaign_start:
                counts["outside_campaign"] += 1
                continue
            digest.update(json.dumps([decision_id, saved, mint]).encode("utf-8") + b"\n")
            mints.add(mint)
            cycles.add(cycle)
            observed_hours.add(saved[:13])
            counts["decisions"] += 1
            market_verdict = evidence.get("market_gate_verdict")
            market_verdicts[
                str(market_verdict)
                if market_verdict in ("eligible", "reject", "observe")
                else "unknown"
            ] += 1
            if verdict != "eligible":
                reasons["baseline_" + verdict] += 1
                continue
            counts["baseline_eligible"] += 1
            # These are the worker's persisted action codes. Never include free-form
            # exception text in the dashboard response.
            category = action.split(":", 1)[0]
            if category == "simulation_failed":
                simulation_failures[_simulation_failure(action)] += 1
            if category in {
                "paper_opened",
                "circuit_breaker",
                "duplicate_skipped",
                "position_limit",
                "deferred_after_paper_open",
                "insufficient_paper_risk_budget",
                "simulation_failed",
                "decision_changed_before_entry",
            }:
                entry_actions[category] += 1
            else:
                entry_actions["other"] += 1
            keep = has_signal_evidence(evidence) and _confirmed_15m(
                evidence, datetime.fromisoformat(saved)
            )
            if keep:
                counts["alternative_eligible"] += 1
            else:
                reasons["additional_15m_gate"] += 1
            if action != "paper_opened" or not pid:
                counts["eligible_without_fill"] += 1
            else:
                counts["recorded_entries"] += 1
                positions[pid] = keep
        if positions and not interrupted:
            performance = summarize_forward_paper(
                journal,
                settings.paper_starting_lamports,
                paper_poll_seconds=settings.paper_exit_interval_seconds,
                matched_position_ids=frozenset(positions),
            )
            for close in performance["matched_closes"]:
                opened, closed = (
                    datetime.fromisoformat(close[key]) for key in ("opened_at", "closed_at")
                )
                if not start <= opened <= closed < end:
                    continue
                baseline.append(close["trade"])
                if positions[close["position_id"]] and _confirmed_15m(
                    close["final_signal"], opened
                ):
                    alternative.append(close["trade"])
                elif positions[close["position_id"]]:
                    reasons["additional_15m_gate_at_fill"] += 1
    base = _metrics(baseline, settings.paper_starting_lamports)
    alt = _metrics(alternative, settings.paper_starting_lamports)
    skipped = len(baseline) - len(alternative)
    # Zero is a known cash outcome only when a validated baseline opportunity exists.
    baseline_net = sum(t["net_lamports"] for t in baseline)
    alternative_net = sum(t["net_lamports"] for t in alternative)
    delta = alternative_net - baseline_net if baseline else None
    return {
        "status": "interrupted_campaign"
        if interrupted
        else "descriptive"
        if baseline
        else "no_verified_closed_trades",
        "paper_only": True,
        "comparison_version": 1,
        "starting_lamports": settings.paper_starting_lamports,
        "market_verdicts": dict(market_verdicts),
        "eligible_entry_actions": dict(entry_actions),
        "simulation_failures": dict(simulation_failures),
        "start_utc": start.isoformat(),
        "end_utc_exclusive": end.isoformat(),
        "study": "matched recorded autonomous opportunities; no replacement trades or resizing",
        "alternative_rule": "current gates plus a confirmed closed 15m signal at decision and fill",
        "cost_basis": "recorded paper cash debit and exit credits, inclusive of modeled costs",
        "distinct_mints": len(mints),
        "autonomous_cycles": len(cycles),
        "hours_with_decisions": len(observed_hours),
        "decisions": counts["decisions"],
        "decision_set_sha256": digest.hexdigest(),
        "baseline_eligible": counts["baseline_eligible"],
        "alternative_eligible": counts["alternative_eligible"],
        "eligible_without_fill": counts["eligible_without_fill"],
        "recorded_entries": counts["recorded_entries"],
        "excluded_rows": {
            key: counts[key]
            for key in ("outside_autonomous_cycle", "other_policy", "outside_campaign")
        },
        "entries_without_comparable_close": counts["recorded_entries"] - len(baseline),
        "skip_counts": dict(reasons),
        "verified_closes_skipped": skipped,
        "baseline": base,
        "alternative": alt,
        "baseline_net_per_opportunity_lamports": round(baseline_net / len(baseline), 2)
        if baseline
        else None,
        "alternative_net_per_opportunity_lamports": round(alternative_net / len(baseline), 2)
        if baseline
        else None,
        "alternative_matched_net_lamports": alternative_net if baseline else None,
        "paired_net_difference_lamports": delta,
        "promotion_ready": False,
    }
