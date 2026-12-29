"""Capture inputs from the existing DEX request at paper candle allocation time."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import astuple, dataclass
from pathlib import Path
from queue import Full, Queue

from solders.pubkey import Pubkey

from .constants import LIVE_EXECUTION_LOCKED
from .journal import TradeJournal
from .market_data import TokenMarket

LOG = logging.getLogger(__name__)
RETENTION_MS = 48 * 3600 * 1000
MAX_CYCLES = 4096


@dataclass(frozen=True, slots=True)
class PoolActivity:
    mint: str
    pool: str | None
    received_ms: int | None
    buys: int | None
    sells: int | None
    admitted: bool


@dataclass(frozen=True, slots=True)
class Sample:
    journal: Path
    decision_ms: int
    pools: tuple[PoolActivity, ...]
    dropped: int


def activity_path(journal: Path) -> Path:
    return journal.with_name(journal.name + ".intake-activity")


def _address(value: object) -> str | None:
    if not isinstance(value, str) or not 32 <= len(value) <= 44:
        return None
    try:
        return value if str(Pubkey.from_string(value)) == value else None
    except ValueError:
        return None


def _pool_activity(
    mint: str, pool: object, market: TokenMarket | None, cutoff: int, admitted: bool
) -> PoolActivity:
    if _address(mint) is None:
        raise ValueError("Invalid intake mint")
    address = _address(pool)
    receipt = (
        market.activity_5m_receipt
        if market and address and market.pair_address == address and market.mint == mint
        else None
    )
    received, buys, sells = receipt if receipt and 0 < receipt[0] <= cutoff else (None, None, None)
    return PoolActivity(mint, address, received, buys, sells, admitted)


def write_sample(sample: Sample) -> None:
    path = activity_path(sample.journal)
    payload = json.dumps([astuple(row) for row in sample.pools], separators=(",", ":"))
    with closing(sqlite3.connect(path, timeout=0.2)) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS samples (id INTEGER PRIMARY KEY, "
            "decision_ms INTEGER NOT NULL, pools TEXT NOT NULL, dropped INTEGER NOT NULL)"
        )
        db.execute("CREATE INDEX IF NOT EXISTS samples_time ON samples(decision_ms)")
        db.execute(
            "INSERT INTO samples(decision_ms,pools,dropped) VALUES (?,?,?)",
            (sample.decision_ms, payload, sample.dropped),
        )
        db.execute(
            "DELETE FROM samples WHERE decision_ms < ?", (sample.decision_ms - RETENTION_MS,)
        )
        db.execute(
            "DELETE FROM samples WHERE id <= (SELECT MAX(id) FROM samples) - ?", (MAX_CYCLES,)
        )


_queue: Queue[Sample] = Queue(maxsize=8)
_lock = threading.Lock()
_writer: threading.Thread | None = None
_dropped = 0


def _drain() -> None:
    global _dropped
    while True:
        sample = _queue.get()
        try:
            write_sample(sample)
        except Exception as exc:
            with _lock:
                _dropped += sample.dropped + 1
            LOG.warning("Paper intake capture write failed (%s)", type(exc).__name__)
        finally:
            _queue.task_done()


def offer_intake_activity(
    journal: TradeJournal,
    decision_ms: int,
    offered: Sequence[str],
    candidates: Mapping[str, dict[str, object]],
    markets: Mapping[str, TokenMarket],
    admitted: Sequence[str],
) -> None:
    global _writer, _dropped
    if (
        not LIVE_EXECUTION_LOCKED
        or os.getenv("LIVE_TRADING_ENABLED", "").lower() != "false"
        or os.getenv("PAPER_INTAKE_ACTIVITY_CAPTURE", "").lower() != "true"
    ):
        return
    try:
        if (
            len(offered) > 100
            or len(set(offered)) != len(offered)
            or not set(admitted) <= set(offered)
        ):
            raise ValueError("Inconsistent paper intake")
        pools = tuple(
            _pool_activity(
                mint,
                candidates[mint].get("pair_address"),
                markets.get(mint),
                decision_ms,
                mint in admitted,
            )
            for mint in offered
        )
        with _lock:
            if _writer is None or not _writer.is_alive():
                _writer = threading.Thread(target=_drain, name="paper-intake-activity", daemon=True)
                _writer.start()
            try:
                _queue.put_nowait(Sample(journal.path, decision_ms, pools, _dropped))
            except Full:
                _dropped += 1
            else:
                _dropped = 0
    except Exception as exc:
        with _lock:
            _dropped += 1
        LOG.warning("Paper intake capture unavailable (%s)", type(exc).__name__)


def status(journal: Path) -> dict[str, int | None]:
    path = activity_path(journal).resolve()
    if not path.exists():
        return {"cycles": 0}
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=0.2)) as db:
        cycles, first, last, dropped, latest = db.execute(
            "SELECT COUNT(*), MIN(decision_ms), MAX(decision_ms), COALESCE(SUM(dropped),0), "
            "(SELECT pools FROM samples ORDER BY id DESC LIMIT 1) FROM samples"
        ).fetchone()
    pools = [PoolActivity(*item) for item in json.loads(latest)] if latest else []
    return {
        "cycles": cycles,
        "first_ms": first,
        "last_ms": last,
        "recorded_drops": dropped,
        "eligible": len(pools),
        "admitted": sum(p.admitted for p in pools),
        "complete_counts": sum(p.buys is not None and p.sells is not None for p in pools),
        "complete_outside_intake": sum(
            not p.admitted and p.buys is not None and p.sells is not None for p in pools
        ),
    }


if __name__ == "__main__":
    print(json.dumps(status(Path(os.environ["TRADE_STATE_PATH"]))))
