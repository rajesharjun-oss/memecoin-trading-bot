"""Watch-only Pump launch storage. Its database is never an input to either strategy."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import count
from pathlib import Path
from typing import Any

from . import pump_watch_recorder
from .constants import LIVE_EXECUTION_LOCKED, PUMP_PROGRAM_ID
from .memecoin_universe import PAPER_UNIVERSE_ID, classified_mints
from .ohlcv import PoolCandle
from .pump_launch import PUMP_MINT_AUTHORITY, verified_launches

LOG = logging.getLogger(__name__)
DAY = 86400
DB_NAME = "pump-launch-watch-v1.sqlite3"
_PUMP_SCANS = count()


def enabled() -> bool:
    return (
        LIVE_EXECUTION_LOCKED
        and os.getenv("LIVE_TRADING_ENABLED", "").lower() == "false"
        and os.getenv("PUMP_LAUNCH_WATCH_ENABLED", "").lower() == "true"
        and bool(os.getenv("TRADE_STATE_PATH"))
    )


def signature_address(program: str) -> str:
    # One in five ordinary Pump lookups samples the mint authority instead.
    if program == PUMP_PROGRAM_ID and enabled() and next(_PUMP_SCANS) % 5 == 0:
        return PUMP_MINT_AUTHORITY
    return program


def _path() -> Path:
    return Path(os.environ["TRADE_STATE_PATH"]).resolve().with_name(DB_NAME)


@contextmanager
def _db(*, create: bool = False, readonly: bool = False) -> Iterator[sqlite3.Connection]:
    uri = _path().as_uri() + "?mode=" + ("ro" if readonly else "rwc" if create else "rw")
    db = sqlite3.connect(uri, uri=True, timeout=0.15)
    try:
        db.execute("PRAGMA foreign_keys=ON")
        if create:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS launches(mint TEXT PRIMARY KEY,curve TEXT NOT NULL,
              signature TEXT NOT NULL,slot INTEGER NOT NULL,chain_time INTEGER NOT NULL,
              first_seen INTEGER NOT NULL,kind TEXT NOT NULL,universe TEXT NOT NULL,
              reserved_at INTEGER NOT NULL DEFAULT 0,outcome TEXT NOT NULL DEFAULT 'waiting');
            CREATE TABLE IF NOT EXISTS bars(
              mint TEXT NOT NULL REFERENCES launches(mint) ON DELETE CASCADE,
              pool TEXT NOT NULL,t INTEGER NOT NULL,o TEXT NOT NULL,h TEXT NOT NULL,l TEXT NOT NULL,
              c TEXT NOT NULL,v TEXT NOT NULL,observed INTEGER NOT NULL,
              revised INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(mint,pool,t));
            """)
            pump_watch_recorder.install(db)
        with db:
            yield db
    finally:
        db.close()


def observe_transaction(tx: dict[str, Any], signature: str) -> None:
    if not enabled():
        return
    try:
        now = int(time.time())
        launches = [
            p for p in verified_launches(tx, signature, now) if p.mint not in classified_mints()
        ]
        if not launches:
            return
        with _db(create=True) as db:
            db.executemany(
                "INSERT OR IGNORE INTO launches(mint,curve,signature,slot,chain_time,"
                "first_seen,kind,universe) VALUES(?,?,?,?,?,?,?,?)",
                [
                    (
                        p.mint,
                        p.curve,
                        p.signature,
                        p.slot,
                        p.block_time,
                        now,
                        p.instruction,
                        PAPER_UNIVERSE_ID,
                    )
                    for p in launches
                ],
            )
            db.execute("DELETE FROM launches WHERE first_seen<?", (now - 7 * DAY,))
            db.execute(
                "DELETE FROM launches WHERE mint IN (SELECT mint FROM launches "
                "ORDER BY first_seen DESC,mint LIMIT -1 OFFSET 2048)"
            )
    except (OSError, sqlite3.Error, ValueError, TypeError):
        LOG.warning("Pump launch observation unavailable")


@dataclass(frozen=True)
class WatchSlot:
    index: int
    mint: str
    pool: str


def reserve_slot(
    plan: list[tuple[str, tuple[str, ...]]],
    budget: int,
    protected: set[str],
    cache_hits: set[str],
    now: int,
) -> WatchSlot | None:
    if not enabled() or not _path().is_file():
        return None
    try:
        classified = classified_mints()
    except (ValueError, OSError, KeyError):
        LOG.warning("Pump watch classification unavailable")
        return None
    cost = sum(len(frames) for _, frames in plan)
    if cost > budget or budget < 1:
        return None
    index = len(plan)
    if cost == budget:
        for i in range(len(plan) - 1, -1, -1):
            m, fs = plan[i]
            if fs == ("1m",) and m not in protected and m not in classified and m not in cache_hits:
                index = i
                break
        else:
            return None
    try:
        with _db() as db:
            db.execute("BEGIN IMMEDIATE")
            last = db.execute("SELECT max(reserved_at) FROM launches").fetchone()
            if last and last[0] and now - int(last[0]) < 120:
                return None
            rows = db.execute(
                "SELECT mint,curve,reserved_at,outcome FROM (SELECT * FROM launches "
                "WHERE first_seen>=? AND chain_time/60*60+60<=? ORDER BY first_seen DESC,mint "
                "LIMIT 32) ORDER BY reserved_at,first_seen DESC,mint",
                (now - DAY, now),
            )
            scheduled = {m for m, _ in plan}
            for mint, curve, prior, result in rows:
                if mint in scheduled or mint in protected or mint in classified:
                    continue
                if prior and now - prior < (300 if result in ("unavailable", "empty") else 120):
                    continue
                db.execute(
                    "UPDATE launches SET reserved_at=?,outcome='scheduled' WHERE mint=?",
                    (now, mint),
                )
                return WatchSlot(index, mint, curve)
    except (OSError, sqlite3.Error, ValueError):
        LOG.warning("Pump launch watch reservation unavailable")
    return None


def capture(
    mint: str, pool: str, bars: Sequence[PoolCandle], observed: int, *, outcome: str = "observed"
) -> None:
    if not enabled() or not _path().is_file():
        return
    try:
        with _db() as db:
            launch = db.execute("SELECT chain_time FROM launches WHERE mint=?", (mint,)).fetchone()
            if launch is None:
                return
            pump_watch_recorder.install(db)
            first = launch[0] // 60 * 60
            data = [
                (mint, pool, b.opened_at, b.open, b.high, b.low, b.close, b.volume_usd, observed)
                for b in bars
                if b.mint == mint
                and b.pool == pool
                and b.timeframe == "1m"
                and first <= b.opened_at <= observed - 60
                and b.opened_at % 60 == 0
            ]
            db.executemany(
                """INSERT INTO bars(mint,pool,t,o,h,l,c,v,observed) VALUES(?,?,?,?,?,?,?,?,?)
                ON CONFLICT(mint,pool,t) DO UPDATE SET revised=1
                WHERE (o,h,l,c,v)!=(excluded.o,excluded.h,excluded.l,excluded.c,excluded.v)""",
                data,
            )
            db.execute(
                "UPDATE launches SET outcome=? WHERE mint=?",
                (outcome if data or outcome == "unavailable" else "empty", mint),
            )
    except (sqlite3.Error, OSError, ValueError):
        LOG.warning("Pump launch candle storage unavailable")


def report() -> dict[str, object]:
    """Safe read-only, bounded operator view; opening this report never creates a database."""
    if not _path().is_file():
        return {"verified_launches": 0, "candles": 0, "recent": []}
    with _db(readonly=True) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("""SELECT l.mint,l.curve,l.signature,l.slot,l.kind,l.chain_time,
              l.first_seen,l.reserved_at,l.outcome,
              (SELECT count(*) FROM bars b WHERE b.mint=l.mint) AS candles,
              (SELECT max(t) FROM bars b WHERE b.mint=l.mint) AS latest_open
              FROM launches l ORDER BY first_seen DESC,mint LIMIT 32""")
        return {
            "verified_launches": db.execute("SELECT count(*) FROM launches").fetchone()[0],
            "candles": db.execute("SELECT count(*) FROM bars").fetchone()[0],
            "recent": [dict(r) for r in rows],
        }


if __name__ == "__main__":
    print(json.dumps(report()))
