"""Run a read-only one-minute correction report with a JSON list of candle IDs on stdin."""

from __future__ import annotations

import json
import math
import os
import sqlite3
import sys
from pathlib import Path

from solders.pubkey import Pubkey

from memecoin_bot.constants import LIVE_EXECUTION_LOCKED
from memecoin_bot.journal import TradeJournal

MAX_BARS = 64
MAX_INPUT_BYTES = 65_536


def _address(value: object) -> str:
    if not isinstance(value, str) or not 32 <= len(value) <= 44:
        raise ValueError("Invalid address")
    if str(Pubkey.from_string(value)) != value:
        raise ValueError("Invalid address")
    return value


def _requests(payload: object) -> list[tuple[str, str, int, list[int]]]:
    if not isinstance(payload, list) or not 1 <= len(payload) <= MAX_BARS:
        raise ValueError("Invalid cohort size")
    requests = []
    seen = set()
    for item in payload:
        if not isinstance(item, dict) or set(item) != {"mint", "pool", "opened_at", "decisions"}:
            raise ValueError("Invalid candle ID")
        opened, decisions = item["opened_at"], item["decisions"]
        if type(opened) is not int or not 0 < opened < 4_102_444_800 or opened % 60:
            raise ValueError("Invalid minute boundary")
        if (
            not isinstance(decisions, list)
            or not 1 <= len(decisions) <= 64
            or any(type(t) is not int or not opened + 60 <= t <= 4_102_444_800 for t in decisions)
        ):
            raise ValueError("Invalid decision times")
        key = _address(item["mint"]), _address(item["pool"]), opened
        if key in seen or len(set(decisions)) != len(decisions):
            raise ValueError("Duplicate candle or decision")
        seen.add(key)
        requests.append((*key, sorted(decisions)))
    return requests


def candle_revision_report(path: Path, payload: object) -> list[dict[str, object]]:
    requests = _requests(payload)
    results = []
    with TradeJournal(path, readonly=True) as journal:
        db = journal._connection
        db.execute("BEGIN")  # All rows reflect one SQLite read snapshot.
        columns = {r[1] for r in db.execute("PRAGMA table_info(pool_candles)")}
        match_bar = " FROM pool_candles WHERE mint=? AND pool=? AND timeframe='1m' AND opened_at=?"
        if not {"first_observed_values_at", "revision_detected_at"} <= columns:
            query = "SELECT NULL, NULL, fetched_at, NULL, NULL" + match_bar
        elif not {"max_price_revision_bps", "max_volume_revision_usd"} <= columns:
            query = (
                "SELECT first_observed_values_at, revision_detected_at, fetched_at, NULL, NULL"
                + match_bar
            )
        else:
            query = (
                "SELECT first_observed_values_at, revision_detected_at, fetched_at, "
                "max_price_revision_bps, max_volume_revision_usd" + match_bar
            )
        for mint, pool, opened, decisions in requests:
            row = db.execute(query, (mint, pool, opened)).fetchone()
            first, revision, last, price, volume = row if row else (None,) * 5
            # A revised legacy row can have zero in both accumulators after an
            # unchanged re-fetch. In that case the correction size is unknown.
            has_size = (
                revision is not None
                and isinstance(price, (int, float))
                and isinstance(volume, (int, float))
                and all(math.isfinite(v) and v >= 0 for v in (price, volume))
                and (price > 0 or volume > 0)
            )
            as_of = []
            for decision in decisions:
                if first is None or first > decision:
                    status = "unobserved"
                elif revision is None or revision > decision:
                    status = "no_revision_detected_yet"
                elif not has_size or last is None or not first <= revision <= last:
                    status = "unmeasured"
                elif last <= decision:
                    status = "retained_max_known"
                else:
                    status = "later_fetches_present"
                as_of.append({"decision": decision, "status": status})
            results.append(
                {
                    "mint": mint,
                    "pool": pool,
                    "opened_at": opened,
                    "found": row is not None,
                    "first_observed_at": first,
                    "first_revision_at": revision,
                    "last_fetched_at": last,
                    "retained_max_price_bps": price if has_size else None,
                    "retained_max_volume_usd": volume if has_size else None,
                    "as_of": as_of,
                }
            )
    return results


def main() -> int:
    if not LIVE_EXECUTION_LOCKED or os.getenv("LIVE_TRADING_ENABLED", "").lower() != "false":
        print("Report requires locked paper mode.", file=sys.stderr)
        return 1
    try:
        data = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
        if len(data) > MAX_INPUT_BYTES:
            raise ValueError("Input too large")
        rows = candle_revision_report(Path(os.environ["TRADE_STATE_PATH"]), json.loads(data))
        print(json.dumps({"live_locked": True, "bars": rows}, allow_nan=False))
    except (KeyError, ValueError, OSError, sqlite3.Error, RecursionError):
        print("Could not produce the scoped candle report.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
