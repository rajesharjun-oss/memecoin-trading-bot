import json
import sqlite3
import sys
from pathlib import Path

import pytest
from solders.pubkey import Pubkey

from memecoin_bot import candle_revision_report as report
from memecoin_bot.journal import TradeJournal
from memecoin_bot.ohlcv import PoolCandle


def test_scoped_retained_maxima_and_historical_cutoffs(tmp_path: Path) -> None:
    path = tmp_path / "fixture.sqlite3"
    mint, pool, other = (str(Pubkey.new_unique()) for _ in range(3))
    with TradeJournal(path) as journal:
        for observed, high, vol in [(680, "1", "100"), (720, "1", "109"), (765, "1.02", "94")]:
            journal.record_pool_candles(
                [PoolCandle(mint, pool, "1m", 600, "1", high, "1", "1", vol)],
                fetched_at=observed,
            )
        journal.record_pool_candles(
            [PoolCandle(mint, other, "1m", 600, "1", "1", "1", "1", "1")], fetched_at=695
        )

    def item(p: str) -> dict[str, object]:
        return {"mint": mint, "pool": p, "opened_at": 600, "decisions": [660, 710, 720, 765]}

    missing = str(Pubkey.new_unique())
    measured, unchanged, absent = report.candle_revision_report(
        path, [item(pool), item(other), item(missing)]
    )
    assert measured["retained_max_price_bps"] == pytest.approx(200)
    assert measured["retained_max_volume_usd"] == 9
    assert measured["as_of"] == [
        {"decision": 660, "status": "unobserved"},
        {"decision": 710, "status": "no_revision_detected_yet"},
        {"decision": 720, "status": "later_fetches_present"},
        {"decision": 765, "status": "retained_max_known"},
    ]
    assert unchanged["first_revision_at"] is None and unchanged["found"] is True
    assert absent["found"] is False and absent["retained_max_price_bps"] is None


@pytest.mark.parametrize("legacy", [True, False])
def test_unmeasured_revision_is_unknown_and_read_only(tmp_path: Path, legacy: bool) -> None:
    path = tmp_path / "old-fixture.sqlite3"
    mint, pool = (str(Pubkey.new_unique()) for _ in range(2))
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE pool_candles (mint, pool, timeframe, opened_at, "
            "first_observed_values_at, revision_detected_at, fetched_at)"
        )
        db.execute("INSERT INTO pool_candles VALUES (?, ?, '1m', 600, 670, 680, 700)", (mint, pool))
        if not legacy:
            db.execute("ALTER TABLE pool_candles ADD COLUMN max_price_revision_bps DEFAULT 0")
            db.execute("ALTER TABLE pool_candles ADD COLUMN max_volume_revision_usd DEFAULT 0")
    db.close()
    request = [{"mint": mint, "pool": pool, "opened_at": 600, "decisions": [700]}]
    (row,) = report.candle_revision_report(path, request)
    assert row["retained_max_price_bps"] is None and row["retained_max_volume_usd"] is None
    assert row["as_of"] == [{"decision": 700, "status": "unmeasured"}]
    absent = tmp_path / "never-created"
    with pytest.raises(sqlite3.OperationalError):
        report.candle_revision_report(absent, request)
    assert not absent.exists()


def test_invalid_or_duplicate_requests_rejected_before_open(tmp_path: Path) -> None:
    address = str(Pubkey.new_unique())
    good = {"mint": address, "pool": address, "opened_at": 600, "decisions": [660]}
    for value in (
        [],
        [good, good],
        [good] * 65,
        [{**good, "pool": "'"}],
        [{**good, "opened_at": 601}],
        [{**good, "decisions": [False]}],
        [{**good, "decisions": [650]}],
        [{**good, "decisions": [670, 670]}],
    ):
        with pytest.raises(ValueError):
            report.candle_revision_report(tmp_path / "unused", value)


def test_cli_requires_explicit_paper_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LIVE_TRADING_ENABLED", raising=False)
    assert report.main() == 1
    monkeypatch.setenv("LIVE_TRADING_ENABLED", "true")
    assert report.main() == 1


def test_volume_only_and_cli_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import io

    path = tmp_path / "fixture.sqlite3"
    mint, pool = (str(Pubkey.new_unique()) for _ in range(2))
    with TradeJournal(path) as journal:
        for stamp, vol in [(680, "5"), (700, "6")]:
            journal.record_pool_candles(
                [PoolCandle(mint, pool, "1m", 600, "1", "1", "1", "1", vol)], fetched_at=stamp
            )
    data = json.dumps([{"mint": mint, "pool": pool, "opened_at": 600, "decisions": [700]}])
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data.encode())))
    monkeypatch.setenv("TRADE_STATE_PATH", str(path))
    monkeypatch.setenv("LIVE_TRADING_ENABLED", "false")
    assert report.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert result["live_locked"] is True
    assert result["bars"][0]["retained_max_price_bps"] == 0
    assert result["bars"][0]["retained_max_volume_usd"] == 1
