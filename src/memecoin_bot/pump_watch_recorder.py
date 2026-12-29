"""Observation-time evidence for the paper-only Pump launch watch."""

from __future__ import annotations

import argparse
import json
import sqlite3

# A transition trigger works with the existing collector's upsert. The readiness trigger
# runs after the batch's final outcome update, so a correction in that batch wins even
# if the new candles and the correction arrived in the same wall-clock second.
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS watch_recorder(
        id INTEGER PRIMARY KEY CHECK(id=1), started_at INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS watch_first_corrections(
        mint TEXT NOT NULL, pool TEXT NOT NULL, t INTEGER NOT NULL, detected_at INTEGER NOT NULL,
        PRIMARY KEY(mint,pool,t),
        FOREIGN KEY(mint,pool,t) REFERENCES bars(mint,pool,t) ON DELETE CASCADE)""",
    """CREATE TABLE IF NOT EXISTS watch_first_ready(
        mint TEXT NOT NULL, pool TEXT NOT NULL,
        last_open INTEGER NOT NULL, seen_at INTEGER NOT NULL,
        PRIMARY KEY(mint,pool),
        FOREIGN KEY(mint,pool,last_open) REFERENCES bars(mint,pool,t) ON DELETE CASCADE)""",
    """CREATE INDEX IF NOT EXISTS watch_revised_by_pool ON bars(mint,pool) WHERE revised=1""",
    """CREATE TRIGGER IF NOT EXISTS watch_first_correction AFTER UPDATE OF revised ON bars
        WHEN OLD.revised=0 AND NEW.revised=1 BEGIN
        INSERT INTO watch_first_corrections(mint,pool,t,detected_at)
        VALUES(NEW.mint,NEW.pool,NEW.t,CAST(strftime('%s','now') AS INTEGER))
        ON CONFLICT(mint,pool,t) DO NOTHING;
        END""",
    """CREATE TRIGGER IF NOT EXISTS watch_first_eight AFTER UPDATE OF outcome ON launches
        WHEN NEW.outcome='observed' BEGIN
        INSERT INTO watch_first_ready(mint,pool,last_open,seen_at)
        SELECT NEW.mint,pool,max(t),CAST(strftime('%s','now') AS INTEGER)
        FROM (
          SELECT b.pool,b.t,row_number() OVER(PARTITION BY b.pool ORDER BY b.t DESC) n
          FROM bars b WHERE b.mint=NEW.mint
          AND b.t BETWEEN CAST(strftime('%s','now') AS INTEGER)-600
                      AND CAST(strftime('%s','now') AS INTEGER)-60
          AND b.observed<=CAST(strftime('%s','now') AS INTEGER)
          AND NOT EXISTS (SELECT 1 FROM bars r WHERE r.mint=b.mint AND r.pool=b.pool
                          AND r.revised=1)
        ) WHERE n<=8 GROUP BY pool
        HAVING count(*)=8 AND max(t)-min(t)=420
           AND max(t)>=CAST(strftime('%s','now') AS INTEGER)-180
        ON CONFLICT(mint,pool) DO NOTHING;
        END""",
    """INSERT OR IGNORE INTO watch_recorder VALUES(1,CAST(strftime('%s','now') AS INTEGER))""",
)


def installed(db: sqlite3.Connection) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='watch_recorder'"
        ).fetchone()
        is not None
    )


def install(db: sqlite3.Connection) -> None:
    """Install atomically in the dedicated watch store. Never retroactively date a flag."""
    if installed(db):
        return
    # SQLite serializes concurrent first-time installers. All DDL is idempotent.
    with db:
        db.execute("BEGIN IMMEDIATE")
        for statement in _SCHEMA:
            db.execute(statement)


def report(db: sqlite3.Connection) -> dict[str, object]:
    """Read a consistent snapshot of the recorder's own evidence."""
    db.row_factory = sqlite3.Row
    db.execute("BEGIN")
    if not installed(db):
        return {"installed": False}
    started = db.execute("SELECT started_at FROM watch_recorder WHERE id=1").fetchone()[0]
    corrections = db.execute(
        """SELECT mint,pool,t AS candle_open,detected_at FROM watch_first_corrections
           ORDER BY detected_at DESC,mint,pool,t LIMIT 16"""
    )
    ready = db.execute(
        "SELECT mint,pool,last_open,seen_at FROM watch_first_ready "
        "ORDER BY seen_at,mint,pool LIMIT 16"
    )
    return {
        "installed": True,
        "started_at": started,
        "launches": db.execute("SELECT count(*) FROM launches").fetchone()[0],
        "candles": db.execute("SELECT count(*) FROM bars").fetchone()[0],
        "dated_corrections": db.execute("SELECT count(*) FROM watch_first_corrections").fetchone()[
            0
        ],
        "undated_corrections": db.execute(
            """SELECT count(*) FROM bars b WHERE revised=1 AND NOT EXISTS (
               SELECT 1 FROM watch_first_corrections r
               WHERE r.mint=b.mint AND r.pool=b.pool AND r.t=b.t)"""
        ).fetchone()[0],
        "ready_pools_since_install": db.execute(
            "SELECT count(*) FROM watch_first_ready"
        ).fetchone()[0],
        "ready": [dict(row) for row in ready],
        "corrections": [dict(row) for row in corrections],
    }


def main() -> None:
    from . import pump_watch as watch

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--install", action="store_true", help="Enable recording on this watch")
    args = parser.parse_args()
    if not watch.enabled():
        parser.exit(1, "Requires an enabled paper-only Pump launch watch.\n")
    if not watch._path().is_file():
        parser.exit(1, "The launch watch has no observation store yet.\n")
    if args.install:
        with watch._db() as db:
            install(db)
    with watch._db(readonly=True) as db:
        print(json.dumps(report(db)))


if __name__ == "__main__":
    main()
