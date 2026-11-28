from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier

from memecoin_bot.journal import TradeJournal
from memecoin_bot.ohlcv import PoolCandle


def test_candle_batch_counts_only_new_keys_and_uses_indexed_lookups(tmp_path: Path) -> None:
    candle = PoolCandle("mint", "pool", "1m", 60, "1", "1", "1", "1", "10")
    revision = replace(candle, volume_usd="20")
    other = [
        replace(candle, mint="second"),
        replace(candle, pool="second"),
        replace(candle, timeframe="5m"),
        replace(candle, opened_at=120),
    ]
    with TradeJournal(tmp_path / "journal") as journal:
        assert journal.record_pool_candles([candle], fetched_at=120) == 1
        db = journal._connection
        db.execute("BEGIN IMMEDIATE")
        statements: list[str] = []
        db.set_trace_callback(statements.append)
        assert (
            journal.record_pool_candles([candle, revision, *other, other[0]], fetched_at=180) == 4
        )
        db.set_trace_callback(None)
        selects = [s for s in statements if s.lstrip().upper().startswith("SELECT")]
        assert len(selects) == 5
        for select in selects:
            plan = [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + select)]
            assert any(
                "SEARCH pool_candles USING" in step and "opened_at=?" in step for step in plan
            )
            assert all("SCAN" not in step for step in plan)
        assert journal.record_pool_candles([revision, *other], fetched_at=200) == 0
        assert db.in_transaction
        assert journal.pool_candles("mint", "pool", "1m")[0]["revision_detected_at"] == 180
        db.rollback()
        rows = journal.pool_candles("mint", "pool", "1m")
        assert len(rows) == 1 and rows[0]["volume_usd"] == "10"
        assert journal.record_pool_candles(other, fetched_at=240) == 4


def test_concurrent_candle_writers_count_each_new_identity_once(tmp_path: Path) -> None:
    path = tmp_path / "journal"
    with TradeJournal(path):
        pass
    ready = Barrier(2, timeout=10)
    candle = PoolCandle("mint", "pool", "1m", 60, "1", "1", "1", "1", "10")

    def write() -> int:
        with TradeJournal(path) as journal:
            ready.wait()
            return journal.record_pool_candles([candle, candle], fetched_at=120)

    with ThreadPoolExecutor(max_workers=2) as executor:
        writers = [executor.submit(write) for _ in range(2)]
        assert sorted(writer.result(timeout=20) for writer in writers) == [0, 1]
