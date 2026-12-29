from __future__ import annotations

import json
import logging
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import httpx
import pytest
from solders.pubkey import Pubkey

from memecoin_bot import intake_activity as capture
from memecoin_bot.journal import TradeJournal
from memecoin_bot.market_data import DexScreenerClient, TokenMarket
from memecoin_bot.ohlcv import PoolCandle, PoolMarketObservation
from memecoin_bot.strategy_lab import collect_market_snapshots


def mint() -> str:
    return str(Pubkey.new_unique())


def switched_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LIVE_TRADING_ENABLED", "false")
    monkeypatch.setenv("PAPER_INTAKE_ACTIVITY_CAPTURE", "true")
    monkeypatch.setattr(capture, "_dropped", 0)


def stored(path: Path) -> list[list[Any]]:
    with closing(sqlite3.connect(capture.activity_path(path))) as db:
        return list(
            json.loads(
                db.execute("SELECT pools FROM samples ORDER BY id DESC LIMIT 1").fetchone()[0]
            )
        )


@pytest.mark.parametrize(
    ("sides", "counts"),
    [
        ({"buys": 0, "sells": 0}, (0, 0)),
        ({"buys": 7}, (7, None)),
        ({"buys": False, "sells": -1}, (None, None)),
        ({}, (None, None)),
        ({"buys": "1", "sells": 2**64}, (None, None)),
    ],
)
def test_raw_dex_counts_preserve_unknown_and_use_chosen_pair(
    sides: dict[str, object], counts: tuple[int | None, int | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    m, pool = mint(), mint()
    pair = {
        "chainId": "solana",
        "baseToken": {"address": m},
        "pairAddress": pool,
        "liquidity": {"usd": 4000},
        "txns": {"m5": sides},
    }
    other = {
        **pair,
        "pairAddress": mint(),
        "liquidity": {"usd": 1},
        "txns": {"m5": {"buys": 2, "sells": 3}},
    }
    with DexScreenerClient() as client:
        response = httpx.Response(
            200, json=[pair, other], request=httpx.Request("GET", DexScreenerClient.BASE_URL)
        )
        monkeypatch.setattr(client, "_get", lambda _: response)
        market = client.tokens([m])[m]
    assert market.pair_address == pool and market.activity_5m_receipt is not None
    assert market.activity_5m_receipt[1:] == counts
    assert "activity_5m_receipt" not in market.as_dict()
    assert capture._pool_activity(m, mint(), market, 2**62, True).buys is None
    assert (
        capture._pool_activity(m, pool, market, market.activity_5m_receipt[0] - 1, True).received_ms
        is None
    )


def test_collection_records_full_preselection_roster_and_actual_picks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    switched_on(monkeypatch)
    pools = {mint(): mint() for _ in range(7)}
    mints = list(pools)
    calls = []

    class Dex:
        def __enter__(self) -> Dex:
            return self

        def __exit__(self, *_: object) -> None:
            pass

        def tokens(self, requested: list[str]) -> dict[str, TokenMarket]:
            calls.append(list(requested))
            received = time.time_ns() // 1_000_000
            return {
                m: TokenMarket(
                    m,
                    None,
                    None,
                    None,
                    pools[m],
                    "1",
                    "20000",
                    "90000",
                    "5",
                    1,
                    txns_5m_buys=i,
                    activity_5m_receipt=(received, i, 0),
                )
                for i, m in enumerate(mints)
                if m in requested and m != mints[-2]
            }

    class Candles:
        def __enter__(self) -> Candles:
            return self

        def __exit__(self, *_: object) -> None:
            pass

        def candles(self, *args: object, **kwargs: object) -> list[PoolCandle]:
            return []

        def pool_markets(self, requested: dict[str, str]) -> list[PoolMarketObservation]:
            return []

    monkeypatch.setattr("memecoin_bot.strategy_lab.DexScreenerClient", Dex)
    monkeypatch.setattr("memecoin_bot.strategy_lab.GeckoTerminalOhlcvClient", Candles)
    with TradeJournal(tmp_path / "paper") as j:
        for m, p in pools.items():
            j.upsert_discovery_candidate(
                mint=m,
                source_program="test",
                audit_status="safe",
                audit_summary=None,
                top10_concentration_bps=None,
                decimals=6,
                market={"pair_address": p},
            )
        collect_market_snapshots(
            j, candidate_intake_limit=4, active_candidate_priority=lambda c: c["mint"] != mints[-1]
        )
        capture._queue.join()
        rows = stored(j.path)
        assert {r[0] for r in rows} == set(mints[:-1])
        assert len(calls) == 1
        admitted = (j.runtime_state("paper_candle_intake") or {})["mints"]
        assert isinstance(admitted, list) and len(admitted) == 4
        assert {r[0] for r in rows if r[-1]} == set(admitted)
        assert next(r[2:5] for r in rows if r[0] == mints[-2]) == [None, None, None]
        assert capture.status(j.path)["complete_counts"] == 5


@pytest.mark.parametrize(
    ("flag", "live", "lock"),
    [(None, "false", True), ("true", "true", True), ("true", "false", False)],
)
def test_off_by_default_and_requires_paper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str | None, live: str, lock: bool
) -> None:
    monkeypatch.delenv("PAPER_INTAKE_ACTIVITY_CAPTURE", raising=False)
    if flag:
        monkeypatch.setenv("PAPER_INTAKE_ACTIVITY_CAPTURE", flag)
    monkeypatch.setenv("LIVE_TRADING_ENABLED", live)
    monkeypatch.setattr(capture, "LIVE_EXECUTION_LOCKED", lock)
    with TradeJournal(tmp_path / "paper") as j:
        capture.offer_intake_activity(j, 1, [], {}, {}, ())
        capture._queue.join()
        assert not capture.activity_path(j.path).exists()


def test_write_failure_is_isolated_and_recorded_on_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    switched_on(monkeypatch)

    def fail(_: capture.Sample) -> None:
        raise OSError("private diagnostic detail")

    with TradeJournal(tmp_path / "paper") as j:
        with monkeypatch.context() as scoped:
            scoped.setattr(capture, "write_sample", fail)
            with caplog.at_level(logging.WARNING):
                capture.offer_intake_activity(j, 1, [], {}, {}, ())
                capture._queue.join()
        capture.offer_intake_activity(j, 2, [], {}, {}, ())
        capture._queue.join()
        assert capture.status(j.path)["recorded_drops"] == 1
        assert "private diagnostic detail" not in caplog.text


def test_both_retention_limits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(capture, "MAX_CYCLES", 2)
    path = tmp_path / "paper"
    for at in (1, 2, 3, capture.RETENTION_MS + 3):
        capture.write_sample(capture.Sample(path, at, (), 0))
        if at == 3:
            assert capture.status(path)["first_ms"] == 2
    assert capture.status(path)["first_ms"] == 3
