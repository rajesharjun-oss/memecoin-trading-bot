"""Optional paper research tap for scheduled, validated network responses."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from queue import Full, Queue

from .constants import LIVE_EXECUTION_LOCKED
from .journal import TradeJournal
from .ohlcv import PoolCandle

LOG = logging.getLogger(__name__)
MAX_BATCHES = 4096
RETENTION = 48 * 3600
LOOKBACK = 48 * 60
FIELDS = ("open", "high", "low", "close", "volume_usd")


@dataclass(frozen=True, slots=True)
class Batch:
    journal: Path
    received: int
    candles: tuple[PoolCandle, ...]
    dropped: int


def capture_path(path: Path) -> Path:
    return path.with_name(path.name + ".revision-research")


def write_batch(batch: Batch) -> None:
    first = batch.candles[0]
    with TradeJournal(batch.journal, readonly=True) as journal:
        rows = journal.pool_candles(first.mint, first.pool, "1m", limit=96)
    originals = {row["opened_at"]: row for row in rows}
    events = []
    for bar in batch.candles:
        row = originals.get(bar.opened_at)
        if row is None or row["revision_detected_at"] != batch.received:
            continue
        seen = row["first_observed_values_at"]
        if type(seen) is not int or not bar.opened_at + 60 <= seen < batch.received:
            continue
        before = [str(row[field]) for field in FIELDS]
        after = [str(getattr(bar, field)) for field in FIELDS]
        if any(len(value) > 80 for value in before + after):
            raise ValueError("Correction value exceeds research storage limit")
        if any(Decimal(a) != Decimal(b) for a, b in zip(before, after, strict=True)):
            events.append(
                {"opened": bar.opened_at, "first_seen": seen, "before": before, "after": after}
            )
    db = sqlite3.connect(capture_path(batch.journal), timeout=0.2)
    try:
        with db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS capture (id INTEGER PRIMARY KEY, "
                "received INTEGER NOT NULL, mint TEXT NOT NULL, pool TEXT NOT NULL, "
                "dropped INTEGER NOT NULL, changes TEXT NOT NULL, UNIQUE(received,mint,pool))"
            )
            db.execute(
                "INSERT INTO capture(received,mint,pool,dropped,changes) VALUES (?,?,?,?,?) "
                "ON CONFLICT(received,mint,pool) DO UPDATE SET changes='null', "
                "dropped=capture.dropped+excluded.dropped",
                (batch.received, first.mint, first.pool, batch.dropped, json.dumps(events)),
            )
            db.execute(
                "DELETE FROM capture WHERE received < ? OR id <= (SELECT MAX(id) FROM capture)-?",
                (batch.received - RETENTION, MAX_BATCHES),
            )
    finally:
        db.close()


_queue: Queue[Batch] = Queue(maxsize=16)
_lock = threading.Lock()
_writer: threading.Thread | None = None
_dropped = 0


def _drain() -> None:
    global _dropped
    while True:
        batch = _queue.get()
        try:
            write_batch(batch)
        except Exception as exc:
            with _lock:
                _dropped += batch.dropped + 1
            LOG.warning("Candle correction capture failed (%s)", type(exc).__name__)
        finally:
            _queue.task_done()


def offer_batch(journal: TradeJournal, candles: Sequence[PoolCandle], received: int) -> None:
    global _writer, _dropped
    if (
        not LIVE_EXECUTION_LOCKED
        or os.getenv("LIVE_TRADING_ENABLED", "").lower() != "false"
        or os.getenv("PAPER_CANDLE_REVISION_CAPTURE", "").lower() != "true"
    ):
        return
    try:
        recent = tuple(
            b
            for b in candles
            if b.timeframe == "1m" and received - LOOKBACK <= b.opened_at <= received - 60
        )
        if not recent:
            return
        with _lock:
            if _writer is None or not _writer.is_alive():
                _writer = threading.Thread(
                    target=_drain, name="paper-correction-capture", daemon=True
                )
                _writer.start()
            try:
                _queue.put_nowait(Batch(journal.path, received, recent, _dropped))
            except Full:
                _dropped += 1
            else:
                _dropped = 0
    except Exception as exc:
        LOG.warning("Candle correction capture unavailable (%s)", type(exc).__name__)
