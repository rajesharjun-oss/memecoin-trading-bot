"""Explain recorded pullback rejections using only evidence available at the decision."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from . import pattern_run, pattern_signals
from .config import Settings
from .journal import TradeJournal
from .memecoin_universe import PAPER_UNIVERSE_ID, classified_mints
from .pattern_run import settings_for_run
from .pattern_signals import pattern_signal
from .strategy_lab import Candle, analyze_entry, load_verified_candles
from .virtual_run import _freeze


class EvidenceUnavailable(ValueError):
    """The saved data cannot establish the original inputs."""


@dataclass(frozen=True, slots=True)
class Lookback:
    bars: int
    history_status: str
    outcome: str
    revised_opens: tuple[int, ...]


def explain(bars: list[Candle], at: int, minimum_liquidity: float) -> tuple[Lookback, ...]:
    """Run the frozen evaluator on successively longer tails until it stopped."""
    attempts = []
    for size in (12, 13, 14):
        if len(bars) < size:
            break
        window = bars[-size:]
        outcome = pattern_signal("pullback_5m", window, at, minimum_liquidity).status
        revised = tuple(
            c.opened_at
            for c in window
            if c.revision_detected_at is not None and c.revision_detected_at <= at
        )
        if outcome == "invalid_or_revised_candle" and revised:
            history = analyze_entry(
                window,
                timeframe="5m",
                minimum_candles=size,
                minimum_liquidity_usd=minimum_liquidity,
                as_of=at,
            ).status
        elif outcome in {"no_breakout", "no_first_retest", "triggered", "candle_liquidity"}:
            history = "ready"
        else:
            history = outcome
        attempts.append(Lookback(size, history, outcome, revised))
        if outcome not in {"no_breakout", "no_first_retest"}:
            break
    return tuple(attempts)


class HistoricalCandles(TradeJournal):
    """Read the same bounded projections as the paper worker, at a historical cutoff."""

    def __init__(self, path: Path) -> None:
        super().__init__(path, readonly=True)
        self.cutoff = 0

    def pool_candles(
        self, mint: str, pool: str, timeframe: str, *, limit: int = 300
    ) -> list[dict[str, object]]:
        # The journal retains the first OHLCV values and the first detected revision.
        rows = self._connection.execute(
            """SELECT opened_at, open_usd, high_usd, low_usd, close_usd, volume_usd,
                first_fetched_at, first_observed_values_at,
                CASE WHEN revision_detected_at <= ? THEN revision_detected_at END
               FROM pool_candles WHERE mint=? AND pool=? AND timeframe=?
                AND (first_fetched_at <= ? OR first_fetched_at IS NULL)
               ORDER BY opened_at DESC LIMIT ?""",
            (self.cutoff, mint, pool, timeframe, self.cutoff, min(limit, 300)),
        ).fetchall()
        keys = (
            "opened_at",
            "open",
            "high",
            "low",
            "close",
            "volume_usd",
            "first_fetched_at",
            "first_observed_values_at",
            "revision_detected_at",
        )
        if any(row[6] is None or row[7] is None for row in rows):
            raise EvidenceUnavailable("Missing candle observation time")
        return [
            {**dict(zip(keys, row, strict=True)), "fetched_at": row[6]}
            for row in reversed(rows)
            if row[7] <= self.cutoff
        ]

    def market_snapshots(self, mint: str, *, limit: int = 300) -> list[dict[str, object]]:
        rows = self._connection.execute(
            """SELECT observed_at, captured_at, pool, liquidity_usd FROM market_snapshots
               WHERE mint=? AND observed_at <= ? AND (captured_at <= ? OR captured_at IS NULL)
               ORDER BY observed_at DESC LIMIT ?""",
            (mint, self.cutoff, self.cutoff, min(limit, 300)),
        ).fetchall()
        if any(row[1] is None for row in rows):
            raise EvidenceUnavailable("Missing liquidity observation time")
        return [
            dict(zip(("observed_at", "captured_at", "pool", "liquidity_usd"), row, strict=True))
            for row in reversed(rows)
        ]


def explain_decision(
    source: HistoricalCandles, arm: TradeJournal, seq: int, minimum_liquidity: float
) -> dict[str, Any]:
    decision = arm._connection.execute(
        "SELECT mint, cycle, observed_at, signal, result FROM pattern_decisions WHERE seq=?", (seq,)
    ).fetchone()
    if decision is None:
        return {"decision": seq, "status": "decision_not_found"}
    mint, cycle, saved, signal, result = decision
    output = {"decision": seq, "recorded_signal": signal, "recorded_result": result}
    if signal != "invalid_or_revised_candle":
        return {**output, "status": "not_target_rejection"}
    event = source._connection.execute(
        """SELECT json_extract(evidence_json,'$.decision_as_of'),
                  json_extract(evidence_json,'$.pool')
           FROM strategy_decisions WHERE rowid=? AND mint=? AND created_at=?
           AND json_extract(evidence_json,'$.decision_cycle_id')=?""",
        (seq, mint, saved, cycle),
    ).fetchone()
    if not event or type(event[0]) is not int or not isinstance(event[1], str) or not event[1]:
        return {**output, "status": "source_evidence_unavailable"}
    at, pool = event
    output.update(token=classified_mints().get(mint), decision_as_of=at)
    traces = []
    try:
        for cutoff in (at - 1, at):
            source.cutoff = cutoff
            bars = load_verified_candles(source, mint, pool, "5m", now=at)
            traces.append(explain(bars, at, minimum_liquidity))
    except EvidenceUnavailable:
        return {**output, "status": "observation_time_unknown"}
    before, inclusive = traces
    if before != inclusive:
        return {
            **output,
            "status": "same_second_ambiguous",
            "strict_before": [asdict(x) for x in before],
            "through_decision_second": [asdict(x) for x in inclusive],
        }
    if not inclusive or inclusive[-1].outcome != signal:
        return {**output, "status": "replay_mismatch"}
    return {**output, "status": "reproduced", "lookbacks": [asdict(x) for x in inclusive]}


def report(
    source_path: Path, state: Path, decisions: list[int], settings: Settings
) -> list[dict[str, Any]]:
    if not 1 <= len(decisions) <= 50 or any(not 0 < seq < 2**63 for seq in decisions):
        raise ValueError("Request between 1 and 50 positive decision numbers")
    path = state / "pullback_5m.sqlite3"
    frozen = settings_for_run(settings, path)
    fingerprint = hashlib.sha256(_freeze(frozen).encode())
    for module in (pattern_run, pattern_signals):
        if not module.__file__:
            raise EvidenceUnavailable("Frozen pattern implementation is unavailable")
        fingerprint.update(Path(module.__file__).read_bytes().replace(b"\r\n", b"\n"))
    with (
        closing(HistoricalCandles(source_path)) as source,
        TradeJournal(path, readonly=True) as arm,
    ):
        manifest = arm.runtime_state("virtual_run") or {}
        if (
            manifest.get("kind") != "pullback_5m"
            or manifest.get("memecoin_universe_id") != PAPER_UNIVERSE_ID
            or manifest.get("freeze_sha256") != fingerprint.hexdigest()
        ):
            raise EvidenceUnavailable(
                "Use the matching frozen memecoin-only paper release and settings"
            )
        # Release the source read snapshot after each decision so a report cannot hold
        # back WAL checkpoints for the entire batch. Both cutoff variants share it.
        output = []
        for seq in decisions:
            source._connection.execute("BEGIN")
            try:
                output.append(explain_decision(source, arm, seq, frozen.strategy_min_liquidity_usd))
            finally:
                source._connection.rollback()
        return output


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True, help="pattern campaign directory")
    parser.add_argument("decisions", type=int, nargs="+", metavar="SEQ")
    args = parser.parse_args()
    try:
        rows = report(args.source, args.state, args.decisions, Settings.from_env(Path(os.devnull)))
    except EvidenceUnavailable as exc:
        parser.exit(2, f"{exc}\n")
    except (OSError, ValueError, sqlite3.Error):
        parser.exit(2, "Check the decision numbers, read-only journals and paper settings.\n")
    print(json.dumps(rows, allow_nan=False, indent=2))


if __name__ == "__main__":
    main()
