"""Frozen entry definitions for the isolated virtual-SOL experiment."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from math import isfinite
from statistics import median
from typing import Literal

from . import breakout_log
from .config import Settings
from .forward_performance import has_signal_evidence
from .journal import TradeJournal
from .strategy import StrategyDecision
from .strategy_lab import Candle, Timeframe, analyze_entry, load_verified_candles

Pattern = Literal["breakout_1m", "pullback_5m"]
PATTERNS: tuple[Pattern, Pattern] = ("breakout_1m", "pullback_5m")
STARTING_CASH = 1_000_000_000
ENTRY_CAP = 10_000_000


@dataclass(frozen=True, slots=True)
class PatternSignal:
    status: str
    bar: int | None = None
    breakout: int | None = None
    level: float | None = None
    close: float | None = None
    volume: float | None = None
    median_volume: float | None = None


def pattern_signal(
    name: Pattern, bars: list[Candle], at: int, minimum_liquidity: float
) -> PatternSignal:
    frame: Timeframe = "1m" if name == "breakout_1m" else "5m"
    period = 60 if frame == "1m" else 300
    last_status = "collecting"
    for offset in (0,) if frame == "1m" else (1, 2, 3):
        count = 11 + offset
        if len(bars) < count:
            break
        window = bars[-count:]
        last = window[-1]
        if any(
            c.source != "geckoterminal_pool_trades"
            or c.opened_at % period
            or c.opened_at + period > at
            or c.revision_detected_at is not None
            or not all(isfinite(v) for v in (c.open, c.high, c.low, c.close, c.volume_delta_usd))
            or not 0 < c.low <= min(c.open, c.close) <= max(c.open, c.close) <= c.high
            or c.volume_delta_usd < 0
            for c in window
        ):
            last_status = "invalid_or_revised_candle"
            break
        quality = analyze_entry(
            window,
            timeframe=frame,
            minimum_candles=count,
            minimum_liquidity_usd=minimum_liquidity,
            as_of=at,
        )
        if quality.status != "ready":
            last_status = quality.status
            break
        if not isfinite(last.liquidity_usd) or last.liquidity_usd < minimum_liquidity:
            return PatternSignal("candle_liquidity")
        prior = window[:10]
        breakout = window[10]
        level = max(c.high for c in prior)
        median_volume = median(c.volume_delta_usd for c in prior)
        if breakout.close <= level:
            last_status = "no_breakout"
            continue
        if frame == "1m" and breakout.volume_delta_usd <= median_volume:
            return PatternSignal("volume_below_confirmation")
        if frame == "5m" and (
            not last.low <= level < last.close or any(c.low <= level for c in window[11:-1])
        ):
            last_status = "no_first_retest"
            continue
        return PatternSignal(
            "triggered",
            last.opened_at,
            breakout.opened_at,
            level,
            last.close,
            breakout.volume_delta_usd,
            median_volume,
        )
    return PatternSignal(last_status)


def assess(
    name: Pattern, decision: StrategyDecision, settings: Settings, journal: TradeJournal
) -> tuple[str, StrategyDecision | None]:
    ev = decision.evidence
    if ev.get("market_gate_verdict") != "eligible":
        return "market_gate", None
    if not has_signal_evidence(ev):
        return "incomplete_market_evidence", None
    pool, at = ev.get("pool"), ev.get("decision_as_of")
    if not isinstance(pool, str) or not pool or type(at) is not int:
        return "incomplete_market_evidence", None
    frame: Timeframe = "1m" if name == "breakout_1m" else "5m"
    bars = load_verified_candles(journal, decision.mint, pool, frame, now=at)
    signal = pattern_signal(name, bars, at, float(settings.strategy_min_liquidity_usd))
    if name == "breakout_1m" and not settings.live_trading_enabled:
        breakout_log.decision(
            journal, decision.mint, pool, ev.get("source_seq"), at, bars, signal.status
        )
    if signal.status != "triggered":
        return signal.status, None
    policy = ev["candle_policy"]
    assert isinstance(policy, dict)
    evidence = {
        **ev,
        "strategy": name,
        "candle_policy": {
            **policy,
            "entry_pattern": {"name": name, "pool": pool, **asdict(signal)},
        },
    }
    return "triggered", StrategyDecision(
        decision.mint, int(str(ev["market_gate_score"])), "eligible", (name,), evidence
    )
