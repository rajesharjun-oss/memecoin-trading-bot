import time
from dataclasses import replace
from pathlib import Path
from queue import Queue

import pytest
from solders.pubkey import Pubkey

from memecoin_bot import revision_capture as capture
from memecoin_bot.journal import TradeJournal
from memecoin_bot.ohlcv import PoolCandle
from memecoin_bot.revision_replay import correction_report
from memecoin_bot.strategy import StrategyDecision
from memecoin_bot.strategy_lab import Candle, analyze_entry


@pytest.mark.parametrize("veto", [False, True])
def test_saved_decision_volume_only_replay(tmp_path: Path, veto: bool) -> None:
    mint, pool = str(Pubkey.new_unique()), str(Pubkey.new_unique())
    path = tmp_path / "fixture"
    now = int(time.time())
    start = now - now % 60 - 480
    originals = []
    with TradeJournal(path) as j:
        for i in range(8):
            price = str(100 + i / 100)
            o = start + i * 60
            raw = PoolCandle(mint, pool, "1m", o, price, price, price, price, "10")
            j.record_pool_candles([raw], fetched_at=o + 60)
            originals.append(
                Candle(
                    o,
                    float(price),
                    float(price),
                    float(price),
                    float(price),
                    10,
                    30000,
                    1,
                    source="geckoterminal_pool_trades",
                    first_fetched_at=o + 60,
                    first_observed_values_at=o + 60,
                )
            )
        sig = analyze_entry(originals, minimum_liquidity_usd=25000, as_of=now)
        assert sig.status == "ready" and sig.score == 55
        other = replace(sig, score=100, confirmed=True)
        frames = {
            "1m": sig,
            "5m": other,
            "15m": replace(other, trend="down") if veto else other,
            "1h": other,
        }
        j.record_collector_signal_observation(
            StrategyDecision(
                mint,
                55,
                "observe",
                (),
                {
                    "pool": pool,
                    "candle_signals": {f: s.as_dict() for f, s in frames.items()},
                    "decision_as_of": now,
                    "latest_closed_candle_at": {"1m": o},
                    "candle_policy": {"minimum_liquidity_usd": "25000", "signal_threshold": 75},
                },
            )
        )
        revised = replace(raw, volume_usd="30", high="101")
        for stamp, bar in [(now + 60, revised), (now + 120, replace(revised, volume_usd="4"))]:
            j.record_pool_candles([bar], fetched_at=stamp)
            capture.write_batch(capture.Batch(path, stamp, (bar,), 0))
        before = correction_report(path, now + 30)
        assert before["events"] == [] and before["entry_flip_pct"] is None
        out = correction_report(path, now + 180)
        assert out["batches"] == 2 and out["first_corrections"] == 1
        assert out["events"][0]["before"][-1] == "10" and out["events"][0]["after"][-1] == "30"
        assert out["compared_decisions"] == 1 and out["volume_score_flips"] == 1
        assert out["entry_flips"] == int(not veto)
        assert out["decisions"][0]["score_after"] == 75
        assert j.pool_candles(mint, pool, "1m")[-1]["volume_usd"] == "10"
        capture.write_batch(capture.Batch(path, now + 60, (revised,), 0))
        ambiguous = correction_report(path, now + 180)
        assert ambiguous["ambiguous_batches"] == 1 and ambiguous["entry_flip_pct"] is None


def test_retention_and_default_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "fixture"
    bar = PoolCandle(
        str(Pubkey.new_unique()), str(Pubkey.new_unique()), "1m", 600, "1", "1", "1", "1", "1"
    )
    monkeypatch.setattr(capture, "MAX_BATCHES", 2)
    monkeypatch.delenv("PAPER_CANDLE_REVISION_CAPTURE", raising=False)
    with TradeJournal(path) as j:
        capture.offer_batch(j, [bar], 720)
        monkeypatch.setenv("PAPER_CANDLE_REVISION_CAPTURE", "true")
        monkeypatch.setenv("LIVE_TRADING_ENABLED", "true")
        capture.offer_batch(j, [bar], 720)
        assert not capture.capture_path(path).exists()
        for stamp in (700, 701, 702):
            capture.write_batch(capture.Batch(path, stamp, (bar,), 1))
        out = correction_report(path, 703)
        assert out["first_batch_at"] == 701 and out["dropped_batches_reported"] == 2
        capture.write_batch(capture.Batch(path, 703 + capture.RETENTION, (bar,), 0))
        assert correction_report(path, 703 + capture.RETENTION)["batches"] == 1


def test_full_queue_and_start_failure_do_not_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIVE_TRADING_ENABLED", "false")
    monkeypatch.setenv("PAPER_CANDLE_REVISION_CAPTURE", "true")
    monkeypatch.setattr(capture, "_dropped", 0)
    monkeypatch.setattr(capture, "_writer", None)
    from threading import Thread

    monkeypatch.setattr(Thread, "start", lambda self: None)
    fake: Queue[capture.Batch] = Queue(maxsize=1)
    monkeypatch.setattr(capture, "_queue", fake)
    with TradeJournal(tmp_path / "fixture") as j:
        bar = PoolCandle(
            str(Pubkey.new_unique()), str(Pubkey.new_unique()), "1m", 600, "1", "1", "1", "1", "1"
        )
        capture.offer_batch(j, [bar], 720)
        capture.offer_batch(j, [bar], 721)
        assert fake.get_nowait().received == 720
        capture.offer_batch(j, [bar], 722)
        assert fake.get_nowait().dropped == 1

        def fail(self: Thread) -> None:
            raise RuntimeError("test")

        monkeypatch.setattr(Thread, "start", fail)
        capture.offer_batch(j, [bar], 723)
        assert fake.empty()
