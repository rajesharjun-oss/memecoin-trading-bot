"""Paper-only observations. Never used to authorise trades or schedule requests."""

from __future__ import annotations

import json
import logging
import os
import stat
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import wraps
from itertools import count
from math import isfinite
from pathlib import Path
from queue import Queue
from typing import TYPE_CHECKING, ParamSpec

from solders.pubkey import Pubkey

from .constants import LIVE_EXECUTION_LOCKED

if TYPE_CHECKING:
    from .journal import TradeJournal
    from .market_data import TokenMarket
    from .ohlcv import GeckoTerminalOhlcvClient, PoolCandle
    from .strategy_lab import Candle

_LOG = logging.getLogger(__name__)
_MAX_BYTES = 16 * 1024 * 1024
_P = ParamSpec("_P")
_queue: Queue[tuple[Path, bytes]] = Queue(maxsize=256)
_lock = threading.Lock()
_writer: threading.Thread | None = None
_session = time.time_ns()
_sequence = count(1)
_drops = 0


def _append(path: Path, line: bytes) -> None:
    # One worker per state directory. No shared SQLite writer or unbounded logs.
    if path.is_symlink() or path.with_suffix(".previous.jsonl").is_symlink():
        raise ValueError("Unexpected log link")
    if path.exists():
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Unexpected log file")
    if path.exists() and path.stat().st_size + len(line) > _MAX_BYTES:
        path.replace(path.with_suffix(".previous.jsonl"))
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags | getattr(os, "O_NONBLOCK", 0), 0o600)
    with os.fdopen(fd, "ab") as output:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Unexpected log file")
        output.write(line)


def _drain() -> None:
    global _drops
    while True:
        path, line = _queue.get()
        try:
            _append(path, line)
        except Exception:
            _drops += 1
            if _drops == 1:
                _LOG.warning("Breakout diagnostic write failed")
        finally:
            _queue.task_done()


def _emit(journal: TradeJournal, event: str, **fields: object) -> None:
    global _writer
    at_ms = time.time_ns() // 1_000_000
    start = os.getenv("PAPER_BREAKOUT_WINDOW_START")
    if start is not None:
        if not start.isascii() or not start.isdecimal() or len(start) > 12:
            return
        # Absolute bounds survive restarts. Never gate the collector itself.
        if not int(start) <= at_ms // 1000 < int(start) + 86_400:
            return
    role = "decisions" if event == "decision" else "collector"
    path = journal.path.with_name(f"breakout-{role}.jsonl")
    line = (
        json.dumps(
            dict(
                session=_session,
                serial=next(_sequence),
                at_ms=at_ms,
                mono_ns=time.monotonic_ns(),
                drops=_drops,
                event=event,
                **fields,
            ),
            separators=(",", ":"),
            allow_nan=False,
        ).encode("ascii")
        + b"\n"
    )
    if len(line) > 32768:
        raise ValueError("Oversize log record")
    with _lock:
        if _writer is None or not _writer.is_alive():
            _writer = threading.Thread(target=_drain, name="breakout-log", daemon=True)
            _writer.start()
    _queue.put_nowait((path, line))


def _optional(fn: Callable[_P, None]) -> Callable[_P, None]:
    @wraps(fn)
    def guarded(*args: _P.args, **kwargs: _P.kwargs) -> None:
        global _drops
        try:
            if (
                LIVE_EXECUTION_LOCKED
                and os.getenv("PAPER_BREAKOUT_DIAGNOSTICS", "").lower() == "true"
                and os.getenv("LIVE_TRADING_ENABLED", "false").lower() == "false"
            ):
                fn(*args, **kwargs)
        except Exception:
            _drops += 1

    return guarded


def _address(value: str) -> str:
    # Only public mint and pool fields, never a whole candidate or provider response.
    if not 32 <= len(value) <= 44 or str(Pubkey.from_string(value)) != value:
        raise ValueError("Invalid market identity")
    return value


@dataclass(frozen=True, slots=True)
class Failure:
    code: str
    bar: int
    field: str | None = None


def first_failure(bars: Sequence[Candle], at: int) -> Failure | None:
    """Mirror the frozen breakout's short-circuit order on the actual 11-bar input."""
    if len(bars) < 11:
        return None
    for bar in bars[-11:]:
        t = bar.opened_at
        if bar.source != "geckoterminal_pool_trades":
            return Failure("wrong_source", t)
        if t % 60:
            return Failure("misaligned_open", t)
        if t + 60 > at:
            return Failure("not_closed", t)
        if bar.revision_detected_at is not None:
            return Failure("revision_detected", t)
        for field in ("open", "high", "low", "close", "volume_delta_usd"):
            if not isfinite(getattr(bar, field)):
                return Failure("non_finite", t, field)
        if bar.low <= 0:
            return Failure("nonpositive_low", t)
        if bar.low > min(bar.open, bar.close):
            return Failure("low_above_body", t)
        if max(bar.open, bar.close) > bar.high:
            return Failure("high_below_body", t)
        if bar.volume_delta_usd < 0:
            return Failure("negative_volume", t)
    return None


@_optional
def decision(
    journal: TradeJournal,
    mint: str,
    pool: str,
    seq: object,
    at: int,
    bars: Sequence[Candle],
    signal: str,
) -> None:
    if signal not in ("invalid_or_revised_candle", "stale") or type(seq) is not int:
        return
    bad = first_failure(bars, at) if signal == "invalid_or_revised_candle" else None
    last = bars[-1]
    failed = next((b for b in bars[-11:] if bad and b.opened_at == bad.bar), None)
    _emit(
        journal,
        "decision",
        mint=_address(mint),
        pool=_address(pool),
        seq=seq,
        as_of=at,
        signal=signal,
        condition=bad.code if bad else ("latest_too_old" if signal == "stale" else "unresolved"),
        field=bad.field if bad else None,
        failed_open=bad.bar if bad else None,
        revision_at=failed.revision_detected_at if failed else None,
        failed_first_fetch=failed.first_fetched_at if failed else None,
        latest_open=last.opened_at,
        latest_first_fetch=last.first_fetched_at,
        latest_first_observed_values_at=last.first_observed_values_at,
        last_closed_open=at // 60 * 60 - 60,
    )


@_optional
def plan(
    journal: TradeJournal,
    selected: Sequence[tuple[str, tuple[str, ...]]],
    mints: Sequence[str],
    markets: Mapping[str, TokenMarket],
    backoff: bool,
) -> None:
    selected_1m = [_address(m) for m, frames in selected if "1m" in frames]
    observations = []
    for mint in mints:
        market = markets.get(mint)
        if market and market.mint == mint and market.pair_address:
            receipt = market.activity_5m_receipt
            if receipt is not None and any(
                v is not None and (type(v) is not int or v < 0) for v in receipt
            ):
                receipt = None
            observations.append((_address(mint), _address(market.pair_address), receipt))
    _emit(
        journal,
        "plan",
        backoff=backoff,
        selected_1m=selected_1m,
        candidates=[_address(m) for m in mints],
        dex_rolling_5m=observations,
    )


@_optional
def cycle_end(journal: TradeJournal, limited: bool) -> None:
    _emit(journal, "cycle_end", rate_limited=limited)


@_optional
def poll(
    journal: TradeJournal,
    mint: str,
    pool: str,
    frame: str,
    event: str,
    *,
    bars: Sequence[PoolCandle] = (),
    cached: bool = False,
) -> None:
    if frame != "1m" or event not in ("selected", "failed", "limited", "returned", "stored"):
        return
    _emit(
        journal,
        event,
        mint=_address(mint),
        pool=_address(pool),
        frame=frame,
        cached=cached,
        count=len(bars),
        recent_opens=[int(b.opened_at) for b in bars[-10:]],
    )


@_optional
def bind(client: GeckoTerminalOhlcvClient, journal: TradeJournal) -> None:
    client.trace_journal = journal


@_optional
def http(
    journal: TradeJournal | None,
    mint: str,
    pool: str,
    frame: str,
    attempt: int,
    status: int | None = None,
) -> None:
    if journal is None or frame != "1m":
        return
    _emit(
        journal,
        "dispatch" if status is None else "response",
        mint=_address(mint),
        pool=_address(pool),
        frame=frame,
        attempt=attempt,
        status=status,
    )
