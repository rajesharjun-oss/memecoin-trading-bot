import hashlib
import json
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
from test_dashboard import _settings
from test_pattern_run import candles

from memecoin_bot import pattern_run, pattern_signals
from memecoin_bot.journal import TradeJournal
from memecoin_bot.memecoin_universe import PAPER_UNIVERSE_ID
from memecoin_bot.ohlcv import PoolCandle
from memecoin_bot.pattern_run import PatternJournal, settings_for_run
from memecoin_bot.pullback_report import EvidenceUnavailable, explain, report
from memecoin_bot.virtual_run import _freeze

AT = 1_800_000_120
MINT = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"


@pytest.mark.parametrize("size", [12, 13, 14])
def test_lookbacks_stop_at_actual_trigger(size: int) -> None:
    bars = candles("5m", AT, size - 11)
    trace = explain(bars, AT, 1000)
    assert (
        trace[-1].outcome
        == pattern_signals.pattern_signal("pullback_5m", bars, AT, 1000).status
        == "triggered"
    )
    assert [x.bars for x in trace] == list(range(12, size + 1))


@pytest.mark.parametrize("revised_size", [13, 14])
def test_usable_no_breakout_before_revised_window(revised_size: int) -> None:
    bars = [replace(c, high=10, close=9, open=9, low=8) for c in candles("5m", AT, 3)]
    bars[-revised_size] = replace(bars[-revised_size], revision_detected_at=AT - 1)
    trace = explain(bars, AT, 1000)
    assert [x.outcome for x in trace] == ["no_breakout"] * (revised_size - 12) + [
        "invalid_or_revised_candle"
    ]
    assert all(x.history_status == "ready" for x in trace[:-1])
    assert trace[-1].history_status == "revised_values"
    assert trace[-1].revised_opens == (bars[-revised_size].opened_at,)


def test_primary_window_can_be_stale_as_well_as_revised() -> None:
    bars = candles("5m", AT, 1)
    bars[0] = replace(bars[0], revision_detected_at=AT)
    (attempt,) = explain(bars, AT + 901, 1000)
    assert (attempt.history_status, attempt.outcome) == ("stale", "invalid_or_revised_candle")


def test_report_reads_decision_time_evidence_and_leaves_outcomes_intact(tmp_path: Path) -> None:
    src = tmp_path / "collector"
    state = tmp_path / "study"
    path = state / "pullback_5m.sqlite3"
    settings = _settings(tmp_path)
    frozen = settings_for_run(settings, path)
    fingerprint = hashlib.sha256(_freeze(frozen).encode())
    for module in (pattern_run, pattern_signals):
        assert module.__file__
        fingerprint.update(Path(module.__file__).read_bytes().replace(b"\r\n", b"\n"))
    pools = ["known", "same_second", "later", "undated", "wrong_cycle"]
    with TradeJournal(src) as source, closing(PatternJournal(path, source, Mock())) as arm:
        arm.prepare()
        arm.set_runtime_state(
            "virtual_run",
            dict(
                kind="pullback_5m",
                memecoin_universe_id=PAPER_UNIVERSE_ID,
                freeze_sha256=fingerprint.hexdigest(),
            ),
        )
        for seq, pool in enumerate(pools, 1):
            at = AT + seq * 9000
            source.record_market_snapshot(
                mint=MINT,
                pool=pool,
                liquidity_usd="100000",
                price_usd="9",
                volume_24h_usd=None,
                observed_at=at - 121,
            )
            records = [
                PoolCandle(MINT, pool, "5m", bar.opened_at, "9", "10", "8", "9", "100")
                for bar in candles("5m", at, 2)
            ]
            for candle in records:
                source.record_pool_candles([candle], fetched_at=candle.opened_at + 300)
            delta = {"known": -1, "same_second": 0, "later": 1, "undated": -1, "wrong_cycle": -1}[
                pool
            ]
            source.record_pool_candles([replace(records[0], high="11")], fetched_at=at + delta)
            if pool == "undated":
                source._connection.execute(
                    "UPDATE pool_candles SET first_observed_values_at=NULL WHERE pool=?", (pool,)
                )
            source._connection.execute(
                """INSERT INTO strategy_decisions
                (decision_id,created_at,mint,score,verdict,reasons_json,evidence_json,action)
                VALUES(?,?,?,0,'observe','[]',?,'observe')""",
                (
                    str(seq),
                    str(at),
                    MINT,
                    json.dumps(dict(decision_cycle_id="cycle", decision_as_of=at, pool=pool)),
                ),
            )
            arm._connection.execute(
                """INSERT INTO pattern_decisions(seq,cycle,mint,observed_at,result,signal)
                VALUES(?,?,?,?,'invalid_or_revised_candle','invalid_or_revised_candle')""",
                (seq, "other" if pool == "wrong_cycle" else "cycle", MINT, str(at)),
            )
    ids = list(range(1, 7))
    results = report(src, state, ids, settings)
    assert [r["status"] for r in results] == [
        "reproduced",
        "same_second_ambiguous",
        "replay_mismatch",
        "observation_time_unknown",
        "source_evidence_unavailable",
        "decision_not_found",
    ]
    assert [w["outcome"] for w in results[0]["lookbacks"]] == [
        "no_breakout",
        "invalid_or_revised_candle",
    ]
    assert results[1]["strict_before"][-1]["outcome"] == "no_breakout"
    assert results[1]["through_decision_second"][-1]["outcome"] == "invalid_or_revised_candle"
    assert report(src, state, ids, settings) == results
    with pytest.raises(EvidenceUnavailable, match="frozen"):
        report(
            src,
            state,
            ids,
            replace(settings, strategy_min_liquidity_usd=settings.strategy_min_liquidity_usd + 1),
        )
    with pytest.raises(ValueError, match="Locked paper"):
        report(src, state, ids, replace(settings, live_trading_enabled=True))
