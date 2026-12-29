"""Describe first corrections and their volume-only effect on saved paper decisions."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .constants import LIVE_EXECUTION_LOCKED
from .journal import TradeJournal
from .revision_capture import FIELDS, LOOKBACK, RETENTION, capture_path
from .strategy_lab import Candle, EntrySignal, analyze_entry, multi_frame_entry_verdict


def _observations(journal: TradeJournal, start: int, end: int) -> list[dict[str, object]]:
    page = journal.collector_signal_observations(limit=100, before=end)
    if (
        len(page) == 100
        and str(page[-1]["created_at"]) > datetime.fromtimestamp(start, UTC).isoformat()
    ):
        if end - start <= 1:
            raise ValueError("Observation page over capacity")
        mid = (start + end) // 2
        return _observations(journal, start, mid) + _observations(journal, mid, end)
    return [r for r in page if datetime.fromisoformat(str(r["created_at"])).timestamp() > start]


def compare(
    observation: dict[str, Any],
    rows: dict[int, dict[str, Any]],
    changes: dict[tuple[int, int], dict[str, Any]],
) -> tuple[str, dict[str, Any] | None]:
    evidence = observation["evidence"]
    tick = evidence.get("decision_as_of")
    signals = evidence.get("candle_signals", {})
    last = evidence.get("latest_closed_candle_at", {}).get("1m")
    if (
        type(tick) is not int
        or type(last) is not int
        or signals.get("1m", {}).get("status") != "ready"
    ):
        return "no_ready_minute_signal", None
    opens = list(range(last - 420, last + 1, 60))
    if any(o not in rows for o in opens):
        return "history_unavailable", None
    revisions = {
        o: rows[o]["revision_detected_at"]
        for o in opens
        if rows[o]["revision_detected_at"] is not None
    }
    if not revisions:
        return "no_detected_revision", None
    first = min(revisions.values())
    if first <= datetime.fromisoformat(observation["created_at"]).timestamp() or first <= tick:
        return "not_before_first_revision", None
    corrected = [o for o in opens if revisions.get(o) == first]
    if not all((first, o) in changes for o in corrected):
        return "first_response_not_captured", None
    if any(
        rows[o].get("first_observed_values_at") is None
        or rows[o].get("first_fetched_at") is None
        or rows[o]["first_observed_values_at"] > tick
        or rows[o]["first_fetched_at"] > tick
        for o in opens
    ):
        return "history_unavailable", None
    if any(changes[first, o]["before"] != [str(rows[o][k]) for k in FIELDS] for o in corrected):
        return "original_values_mismatch", None
    policy = evidence.get("candle_policy", {})
    minute = signals["1m"]
    if (
        minute.get("liquidity_usd") is None
        or set(signals) != {"1m", "5m", "15m", "1h"}
        or not {"signal_threshold", "minimum_liquidity_usd"} <= policy.keys()
    ):
        return "policy_or_frames_missing", None
    bars = [
        Candle(
            o,
            open=float(rows[o]["open"]),
            high=float(rows[o]["high"]),
            low=float(rows[o]["low"]),
            close=float(rows[o]["close"]),
            volume_delta_usd=float(rows[o]["volume_usd"]),
            liquidity_usd=float(minute["liquidity_usd"]),
            samples=1,
            source="geckoterminal_pool_trades",
            first_fetched_at=rows[o]["first_fetched_at"],
            first_observed_values_at=rows[o]["first_observed_values_at"],
            revision_detected_at=rows[o]["revision_detected_at"],
        )
        for o in opens
    ]

    def evaluate(values: list[Candle]) -> EntrySignal:
        return analyze_entry(
            values,
            minimum_liquidity_usd=float(policy["minimum_liquidity_usd"]),
            signal_threshold=int(policy["signal_threshold"]),
            as_of=tick,
        )

    before = evaluate(bars)
    if any(
        before.as_dict()[k] != minute.get(k)
        for k in ("status", "score", "confirmed", "volume_ratio", "trend")
    ):
        return "original_signal_mismatch", None
    frames = {k: EntrySignal(**v) for k, v in signals.items()}
    eligible = multi_frame_entry_verdict(frames)[0]
    if (
        observation["verdict"] not in {"eligible", "observe"}
        or (observation["verdict"] == "eligible") != eligible
    ):
        return "original_verdict_mismatch", None
    # Shadow question only: substitute first-corrected minute volumes into the
    # pre-correction decision. All prices, liquidity and other frames stay fixed.
    after = evaluate(
        [
            replace(b, volume_delta_usd=float(changes[first, b.opened_at]["after"][4]))
            if b.opened_at in corrected
            else b
            for b in bars
        ]
    )
    frames["1m"] = after
    revised_eligible = multi_frame_entry_verdict(frames)[0]
    return "compared", dict(
        decision_at=tick,
        first_correction_at=first,
        corrected_minute_opens=corrected,
        volume_ratio_before=before.volume_ratio,
        volume_ratio_after=after.volume_ratio,
        score_before=before.score,
        score_after=after.score,
        minute_confirmed_before=before.confirmed,
        minute_confirmed_after=after.confirmed,
        candle_entry_before=eligible,
        candle_entry_after=revised_eligible,
    )


def correction_report(path: Path, now: int) -> dict[str, Any]:
    capture = capture_path(path)
    output: dict[str, Any] = {
        "as_of": now,
        "live_locked": LIVE_EXECUTION_LOCKED,
        "batches": 0,
        "first_corrections": 0,
        "compared_decisions": 0,
        "volume_score_flips": 0,
        "entry_flips": 0,
        "entry_flip_pct": None,
        "dropped_batches_reported": 0,
        "ambiguous_batches": 0,
        "events": [],
        "decisions": [],
    }
    if not capture.exists():
        return {**output, "status": "awaiting_capture"}
    db = sqlite3.connect(capture.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)
    try:
        batches = db.execute(
            "SELECT received,mint,pool,dropped,changes FROM capture "
            "WHERE received BETWEEN ? AND ? ORDER BY received,id",
            (now - RETENTION, now),
        ).fetchall()
    finally:
        db.close()
    output["batches"] = len(batches)
    output["first_batch_at"] = batches[0][0] if batches else None
    output["last_batch_at"] = batches[-1][0] if batches else None
    changes: dict[tuple[str, str], dict[tuple[int, int], dict[str, Any]]] = {}
    for at, m, p, dropped, raw in batches:
        output["dropped_batches_reported"] += dropped
        events = json.loads(raw)
        if events is None:
            output["ambiguous_batches"] += 1
            continue
        for event in events:
            changes.setdefault((m, p), {})[at, event["opened"]] = event
            output["events"].append(dict(mint=m, pool=p, received=at, **event))
    output["first_corrections"] = len(output["events"])
    output["ohlcv_order"] = FIELDS
    if not changes:
        return {**output, "status": "no_captured_first_corrections"}
    counts: Counter[str] = Counter()
    with TradeJournal(path, readonly=True) as journal:
        start = min(e["received"] for e in output["events"]) - LOOKBACK
        end = max(e["received"] for e in output["events"])
        observations = _observations(journal, start, end)
        for (mint, pool), events_for_pool in changes.items():
            rows = {int(str(r["opened_at"])): r for r in journal.pool_candles(mint, pool, "1m")}
            for obs in observations:
                ev = obs.get("evidence")
                if obs.get("mint") != mint or not isinstance(ev, dict) or ev.get("pool") != pool:
                    continue
                outcome, result = compare(obs, rows, events_for_pool)
                counts[outcome] += 1
                if result:
                    output["decisions"].append(dict(mint=mint, pool=pool, **result))
    decisions = output["decisions"]
    output.update(
        status="compared" if decisions else "no_matched_decisions",
        outcomes=dict(counts),
        compared_decisions=len(decisions),
        volume_score_flips=sum(r["score_before"] != r["score_after"] for r in decisions),
        entry_flips=sum(r["candle_entry_before"] != r["candle_entry_after"] for r in decisions),
    )
    if decisions:
        output["entry_flip_pct"] = 100 * output["entry_flips"] / len(decisions)
    return output


def main() -> int:
    if not LIVE_EXECUTION_LOCKED or os.getenv("LIVE_TRADING_ENABLED", "").lower() != "false":
        print("Report requires locked paper mode.", file=sys.stderr)
        return 1
    try:
        print(
            json.dumps(
                correction_report(Path(os.environ["TRADE_STATE_PATH"]), int(time.time())),
                allow_nan=False,
            )
        )
    except (KeyError, TypeError, ValueError, sqlite3.Error, OSError):
        print("Correction replay is unavailable.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
