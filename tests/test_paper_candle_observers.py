from __future__ import annotations

import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from solders.pubkey import Pubkey

from memecoin_bot import pump_watch
from memecoin_bot import strategy_lab as lab
from memecoin_bot.journal import TradeJournal
from memecoin_bot.market_data import MarketDataError
from memecoin_bot.ohlcv import PoolCandle


@pytest.mark.parametrize("cached", [False, True])
def test_one_scheduled_fetch_feeds_paper_observers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cached: bool
) -> None:
    mint, pool = str(Pubkey.new_unique()), str(Pubkey.new_unique())
    opened = int(time.time()) // 60 * 60 - 60
    bars = [PoolCandle(mint, pool, "1m", opened, "1", "1", "1", "1", "100")]
    dex, provider = MagicMock(), MagicMock()
    dex.tokens.side_effect = MarketDataError("unavailable")
    provider.minute_cache_hit.return_value = cached
    provider.last_call_cache_hit = cached
    provider.candles.return_value = bars
    for name, client in (("DexScreenerClient", dex), ("GeckoTerminalOhlcvClient", provider)):
        factory = MagicMock()
        factory.return_value.__enter__.return_value = client
        monkeypatch.setattr(lab, name, factory)
    monkeypatch.setattr(lab, "fetch_research_pool_markets", lambda _: [])
    monkeypatch.setattr(pump_watch, "enabled", lambda: True)
    monkeypatch.setattr(pump_watch, "reserve_slot", lambda *_: None)
    capture, offer = MagicMock(), MagicMock()
    monkeypatch.setattr(pump_watch, "capture", capture)
    monkeypatch.setattr(lab, "offer_batch", offer)
    with TradeJournal(tmp_path / "observers.sqlite3") as journal:
        journal.upsert_discovery_candidate(
            mint=mint,
            source_program="test",
            audit_status="blocked",
            audit_summary=None,
            top10_concentration_bps=None,
            decimals=6,
            market={"pair_address": pool, "price_usd": "1"},
        )
        result = lab.collect_market_snapshots(journal, limit=1)
        provider.candles.assert_called_once_with(mint, pool, "1m")
        assert result["authentic_candles_refreshed"] == 1
        assert len(journal.pool_candles(mint, pool, "1m")) == 1
        capture.assert_called_once()
        assert capture.call_args.args[:3] == (mint, pool, bars)
        if cached:
            offer.assert_not_called()
        else:
            offer.assert_called_once()
            assert offer.call_args.args[:2] == (journal, bars)
