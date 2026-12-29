from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from memecoin_bot import pump_watch as watch
from memecoin_bot import pump_watch_recorder as recorder
from memecoin_bot.ohlcv import PoolCandle

NOW = 1_800_000_000
MINUTE = 60


def candle(mint: str, opened: int) -> PoolCandle:
    return PoolCandle(mint, mint + "-pool", "1m", opened, "2", "4", "1", "2", "10")


@pytest.fixture
def clock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    monkeypatch.setenv("PUMP_LAUNCH_WATCH_ENABLED", "true")
    monkeypatch.setenv("LIVE_TRADING_ENABLED", "false")
    monkeypatch.setenv("TRADE_STATE_PATH", str(tmp_path / "unused-trades.sqlite3"))
    original = sqlite3.connect
    tick = [NOW]

    def connect(database: str, *, uri: bool, timeout: float) -> sqlite3.Connection:
        db = original(database, uri=uri, timeout=timeout)
        db.create_function("strftime", 2, lambda fmt, source: str(tick[0]))
        return db

    monkeypatch.setattr(sqlite3, "connect", connect)
    with watch._db(create=True) as db:
        for mint in ("alpha", "bravo"):
            db.execute(
                "INSERT INTO launches(mint,curve,signature,slot,chain_time,"
                "first_seen,kind,universe)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (mint, mint + "-pool", "test", 1, NOW - 3600, NOW - 3600, "create", "test"),
            )
    return tick


def read() -> dict[str, object]:
    with watch._db(readonly=True) as db:
        return recorder.report(db)


def batch(mint: str, last_open: int = NOW - MINUTE) -> list[PoolCandle]:
    return [candle(mint, last_open - MINUTE * i) for i in range(7, -1, -1)]


def test_two_ready_pools_and_first_correction_survive_repeats(clock: list[int]) -> None:
    bars = batch("alpha")
    watch.capture("alpha", "alpha-pool", bars, NOW)
    watch.capture("bravo", "bravo-pool", batch("bravo"), NOW)
    assert read()["ready_pools_since_install"] == 2
    watch.capture("alpha", "alpha-pool", bars, NOW)
    assert read()["dated_corrections"] == 0
    clock[0] += 23
    watch.capture("alpha", "alpha-pool", [replace(bars[-1], close="3")], clock[0])
    clock[0] += 17
    watch.capture("alpha", "alpha-pool", [replace(bars[-1], close="3.5")], clock[0])
    with watch._db() as db:
        recorder.install(db)
    result = read()
    assert result["corrections"] == [
        {"mint": "alpha", "pool": "alpha-pool", "candle_open": NOW - 60, "detected_at": NOW + 23}
    ]
    assert result["ready_pools_since_install"] == 2
    assert result["started_at"] == NOW


@pytest.mark.parametrize("correction_first", [False, True])
def test_same_batch_revision_blocks_even_outside_the_eight(
    clock: list[int], correction_first: bool
) -> None:
    old = candle("alpha", NOW - 11 * MINUTE)
    watch.capture("alpha", "alpha-pool", [old], NOW)
    changed = replace(old, volume_usd="11")
    bars = batch("alpha")
    incoming = [changed, *bars] if correction_first else [*bars, changed]
    watch.capture("alpha", "alpha-pool", incoming, clock[0])
    assert read()["dated_corrections"] == 1
    assert read()["ready_pools_since_install"] == 0


@pytest.mark.parametrize("scenario", ["gap", "stale", "incomplete", "too_few"])
def test_unready_batches_are_excluded(clock: list[int], scenario: str) -> None:
    bars = batch("alpha")
    if scenario == "gap":
        bars[1] = candle("alpha", bars[0].opened_at - 60)
    if scenario == "stale":
        clock[0] = NOW + 121
    if scenario == "incomplete":
        bars[-1] = candle("alpha", NOW)
    if scenario == "too_few":
        bars.pop()
    watch.capture("alpha", "alpha-pool", bars, clock[0])
    assert read()["ready_pools_since_install"] == 0


def test_freshness_boundary_and_same_second_batch_order(clock: list[int]) -> None:
    bars = batch("alpha", NOW - 180)
    watch.capture("alpha", "alpha-pool", bars[:-1], NOW)
    watch.capture("alpha", "alpha-pool", [bars[-1]], NOW)
    watch.capture("alpha", "alpha-pool", [replace(bars[-1], high="5")], NOW)
    result = read()
    assert result["ready"] == [
        {"mint": "alpha", "pool": "alpha-pool", "last_open": NOW - 180, "seen_at": NOW}
    ]
    assert result["dated_corrections"] == 1


def test_upgrade_keeps_legacy_correction_unknown_and_cascades(clock: list[int]) -> None:
    # Construct the old schema state in the isolated test store.
    with watch._db() as db:
        db.execute("DROP TRIGGER watch_first_correction")
        db.execute("DROP TRIGGER watch_first_eight")
        db.execute("DROP TABLE watch_first_corrections")
        db.execute("DROP TABLE watch_first_ready")
        db.execute("DROP TABLE watch_recorder")
        db.execute(
            "INSERT INTO bars VALUES('alpha','alpha-pool',?,'2','4','1','2','10',?,1)",
            (NOW - 60, NOW),
        )
    assert read() == {"installed": False}
    watch.capture("alpha", "alpha-pool", [replace(batch("alpha")[-1], close="3")], NOW)
    assert read()["undated_corrections"] == 1
    assert read()["dated_corrections"] == 0
    watch.capture("bravo", "bravo-pool", batch("bravo"), NOW)
    watch.capture("bravo", "bravo-pool", [replace(batch("bravo")[-1], close="3")], NOW)
    with watch._db() as db:
        db.execute("DELETE FROM launches WHERE mint='bravo'")
    result = read()
    assert result["ready_pools_since_install"] == result["dated_corrections"] == 0
    assert result["undated_corrections"] == 1


def test_rolled_back_correction_does_not_create_evidence(clock: list[int]) -> None:
    watch.capture("alpha", "alpha-pool", batch("alpha"), NOW)
    with pytest.raises(RuntimeError, match="cancel test batch"), watch._db() as db:
        db.execute("UPDATE bars SET revised=1 WHERE mint='alpha'")
        raise RuntimeError("cancel test batch")
    assert read()["dated_corrections"] == 0
    assert read()["ready_pools_since_install"] == 1
