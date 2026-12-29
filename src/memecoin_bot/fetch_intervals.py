"""Read-only, per-mint 1m fetch cadence from retained paper collector logs."""

from __future__ import annotations

import argparse
import json
import stat
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from typing import Any

from .breakout_log import _MAX_BYTES, _address
from .memecoin_universe import classified_mints


@dataclass(slots=True)
class _Series:
    count: int = 0
    last_segment: int = -1
    last_ns: int = 0
    gaps: list[int] = field(default_factory=list)

    def add(self, segment: int, ns: int) -> None:
        if segment == self.last_segment:
            self.gaps.append(ns - self.last_ns)
        self.last_segment, self.last_ns = segment, ns
        self.count += 1

    def summary(self) -> dict[str, int | float | None]:
        ordered = sorted(self.gaps)
        n = len(ordered)
        return {
            "events": self.count,
            "gaps": n,
            "median_s": round(median(ordered) / 1e9, 6) if n else None,
            "p95_s": round(ordered[(95 * n - 1) // 100] / 1e9, 6) if n else None,
        }


@dataclass(slots=True)
class _Mint:
    pools: set[str] = field(default_factory=set)
    starts: _Series = field(default_factory=_Series)
    attempts: _Series = field(default_factory=_Series)
    receipts: _Series = field(default_factory=_Series)
    nonempty: _Series = field(default_factory=_Series)
    cached: int = 0
    first_segment: int | None = None
    last_segment: int = 0
    first_fetch_ms: int | None = None
    last_fetch_ms: int | None = None

    def observed(self, segment: int) -> None:
        if self.first_segment is None:
            self.first_segment = segment
        self.last_segment = segment

    def summary(self, mint: str) -> dict[str, object]:
        return {
            "mint": mint,
            "catalogue_name": classified_mints().get(mint),
            "pool_count": len(self.pools),
            "cache_hits": self.cached,
            "empty_returns": self.receipts.count - self.nonempty.count,
            "retry_attempts": self.attempts.count - self.starts.count,
            "recording_interruptions": self.last_segment
            - (self.first_segment or self.last_segment),
            "first_fetch_ms": self.first_fetch_ms,
            "last_fetch_ms": self.last_fetch_ms,
            "fetch_starts": self.starts.summary(),
            "http_attempts": self.attempts.summary(),
            "successful_returns": self.receipts.summary(),
            "nonempty_returns": self.nonempty.summary(),
        }


def _number(row: dict[str, Any], key: str) -> int:
    value = row[key]
    if type(value) is not int or value < 0:
        raise ValueError("Invalid collector counter")
    return value


def _records(folder: Path) -> Iterator[dict[str, Any]]:
    active = folder / "breakout-collector.jsonl"
    previous = active.with_suffix(".previous.jsonl")
    if active.is_symlink() or previous.is_symlink() or not active.is_file():
        raise ValueError("Missing collector log")
    original = active.stat()
    for path in (previous, active):
        if not path.exists() and path == previous:
            continue
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > _MAX_BYTES:
            raise ValueError("Unexpected collector log")
        with path.open("rb") as stream:
            while line := stream.readline(32769):
                if len(line) > 32768 or not line.endswith(b"\n"):
                    raise ValueError("Incomplete collector record")
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError("Invalid collector record")
                yield row
        after = path.lstat()
        if (
            info.st_ino != after.st_ino
            or info.st_size != after.st_size
            or info.st_mtime_ns != after.st_mtime_ns
            or (path == active and original.st_ino != after.st_ino)
        ):
            raise ValueError("Collector log changed while reading")


def report(
    folder: Path, *, start_ms: int | None = None, end_ms: int | None = None
) -> dict[str, object]:
    """Both endpoints of a measured gap must fall within the same observed segment."""
    if (start_ms is None) != (end_ms is None) or (
        start_ms is not None and end_ms is not None and end_ms <= start_ms
    ):
        raise ValueError("Invalid time window")
    mints: defaultdict[str, _Mint] = defaultdict(_Mint)
    breaks: Counter[str] = Counter()
    segment = 0
    previous: tuple[int, int, int, int, int] | None = None
    first = last = None
    for row in _records(folder):
        ms = _number(row, "at_ms")
        if start_ms is not None and end_ms is not None and not start_ms <= ms < end_ms:
            previous = None
            continue
        first = ms if first is None else min(first, ms)
        last = ms if last is None else max(last, ms)
        session, serial = _number(row, "session"), _number(row, "serial")
        drops, ns = _number(row, "drops"), _number(row, "mono_ns")
        cause = None
        if previous is None:
            segment += 1
        elif session != previous[0]:
            cause = "session_change"
        elif serial != previous[1] + 1 or drops != previous[2]:
            cause = "event_loss_or_reordering"
        elif ms < previous[3] or ns < previous[4]:
            cause = "clock_reversal"
        if cause:
            segment += 1
            breaks[cause] += 1
        previous = session, serial, drops, ms, ns
        event = row["event"]
        if event == "plan":
            if not isinstance(row["candidates"], list) or not isinstance(row["selected_1m"], list):
                raise ValueError("Invalid collector plan")
            for mint in row["candidates"] + row["selected_1m"]:
                mints[_address(mint)].observed(segment)
            continue
        if event == "cycle_end":
            continue
        if row["frame"] != "1m" or event not in (
            "selected",
            "dispatch",
            "response",
            "returned",
            "stored",
            "failed",
            "limited",
        ):
            raise ValueError("Unknown collector event")
        stats = mints[_address(row["mint"])]
        stats.observed(segment)
        stats.pools.add(_address(row["pool"]))
        if event == "dispatch":
            attempt = _number(row, "attempt")
            if attempt < 1:
                raise ValueError("Invalid attempt")
            stats.attempts.add(segment, ns)
            if attempt == 1:
                stats.starts.add(segment, ns)
                if stats.first_fetch_ms is None:
                    stats.first_fetch_ms = ms
                stats.last_fetch_ms = ms
        elif event == "returned":
            # Only emitted after candles() verifies and parses the provider result.
            if type(row["cached"]) is not bool:
                raise ValueError("Unknown fetch origin")
            if row["cached"]:
                stats.cached += 1
            else:
                stats.receipts.add(segment, ns)
                if _number(row, "count"):
                    stats.nonempty.add(segment, ns)
    return {
        "frame": "1m",
        "requested_start_ms": start_ms,
        "requested_end_exclusive_ms": end_ms,
        "first_observed_ms": first,
        "last_observed_ms": last,
        "segments": segment,
        "breaks": dict(breaks),
        "scope": "observed_intervals_only",
        "tokens": [mints[m].summary(m) for m in sorted(mints)],
    }


def _utc_ms(value: str) -> int:
    instant = datetime.fromisoformat(value)
    if instant.tzinfo is None or instant.microsecond % 1000:
        raise ValueError("Specify a timezone and millisecond precision or coarser")
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    return (instant - epoch) // (datetime.resolution * 1000)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--start", type=_utc_ms)
    parser.add_argument("--end", type=_utc_ms)
    args = parser.parse_args()
    try:
        result = report(args.directory, start_ms=args.start, end_ms=args.end)
    except (OSError, KeyError, ValueError, TypeError, RecursionError, OverflowError):
        parser.error(
            "Use a readable, stable collector log with monotonic timing and a valid window."
        )
    print(json.dumps(result, allow_nan=False))


if __name__ == "__main__":
    main()
