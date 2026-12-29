from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from solders.pubkey import Pubkey

from memecoin_bot import breakout_log as trace
from memecoin_bot.fetch_intervals import main, report
from memecoin_bot.memecoin_universe import classified_mints
from memecoin_bot.ohlcv import GeckoTerminalOhlcvClient, OhlcvError

A, B, C = list(classified_mints())[:3]
POOL = str(Pubkey.new_unique())
FILE = "breakout-collector.jsonl"


def event(at: int, mint: str = A, /, **fields: object) -> dict[str, Any]:
    return dict(
        {
            "event": "dispatch",
            "mint": mint,
            "pool": POOL,
            "attempt": 1,
            "frame": "1m",
            "session": 1,
            "at_ms": at * 1000,
            "mono_ns": at * 10**9,
            "drops": 0,
        },
        **fields,
    )


def write(folder: Path, rows: list[dict[str, Any]], split: int = 0) -> None:
    lines = [json.dumps({"serial": i, **row}) + "\n" for i, row in enumerate(rows, 1)]
    if split:
        (folder / FILE).with_suffix(".previous.jsonl").write_text("".join(lines[:split]))
    (folder / FILE).write_text("".join(lines[split:]))


def test_per_mint_rotation_and_long_gaps(tmp_path: Path) -> None:
    rows = [event(0, event="plan", candidates=[A, B, C], selected_1m=[A, B]), event(0), event(0, B)]
    t = 0
    for seconds in [*range(1, 20), 3600]:
        t += seconds
        rows.append(event(t))
    rows.append(event(t, B, pool=str(Pubkey.new_unique())))
    write(tmp_path, rows, split=12)
    result: Any = report(tmp_path)
    assert result["segments"] == 1 and not result["breaks"]
    by_mint = {row["mint"]: row for row in result["tokens"]}
    assert by_mint[A]["catalogue_name"] == classified_mints()[A]
    assert by_mint[A]["fetch_starts"] == {"events": 21, "gaps": 20, "median_s": 10.5, "p95_s": 19}
    assert by_mint[B]["pool_count"] == 2
    assert by_mint[B]["first_fetch_ms"] == 0 and by_mint[B]["last_fetch_ms"] == 3_790_000
    assert by_mint[C]["first_fetch_ms"] is None and by_mint[C]["last_fetch_ms"] is None
    assert by_mint[B]["fetch_starts"]["p95_s"] == 3790
    assert by_mint[C]["fetch_starts"] == {"events": 0, "gaps": 0, "median_s": None, "p95_s": None}


@pytest.mark.parametrize(
    "cut", [{"session": 2}, {"serial": 10}, {"drops": 1}, {"mono_ns": 1}, {"at_ms": 5}]
)
def test_no_gap_across_unobserved_boundary(tmp_path: Path, cut: dict[str, int]) -> None:
    write(tmp_path, [event(5), event(999, **cut)])
    result: Any = report(tmp_path)
    assert result["segments"] == 2 and sum(result["breaks"].values()) == 1
    assert result["tokens"][0]["recording_interruptions"] == 1
    assert result["tokens"][0]["empty_returns"] == 0
    assert result["tokens"][0]["fetch_starts"]["gaps"] == 0
    assert result["tokens"][0]["fetch_starts"]["median_s"] is None


def test_utc_bounds_and_monotonic_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    write(tmp_path, [event(0), event(60), event(120, mono_ns=119_500_000_000), event(180)])
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "cadence",
            str(tmp_path),
            "--start",
            "1970-01-01T01:01:00+01:00",
            "--end",
            "1970-01-01T00:03:00Z",
        ],
    )
    main()
    result = json.loads(capsys.readouterr().out)
    assert result["first_observed_ms"] == 60000 and result["last_observed_ms"] == 120000
    assert result["tokens"][0]["fetch_starts"] == {
        "events": 2,
        "gaps": 1,
        "median_s": 59.5,
        "p95_s": 59.5,
    }
    with pytest.raises(ValueError):
        report(tmp_path, start_ms=1)
    with pytest.raises(ValueError):
        report(tmp_path, start_ms=2, end_ms=1)


def test_mock_http_fetches_retries_cache_and_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PAPER_BREAKOUT_DIAGNOSTICS", "true")
    monkeypatch.setenv("LIVE_TRADING_ENABLED", "false")
    clock = MagicMock()
    times = iter([0, 1, 2, 3, 4, 30, 60, 61, 120, 121, 122, 180, 181, 182])
    clock.monotonic_ns.side_effect = lambda: next(times) * 10**9
    clock.time_ns.return_value = 10**18
    monkeypatch.setattr(trace, "time", clock)
    monkeypatch.setattr("memecoin_bot.ohlcv.time.sleep", lambda _: None)
    j = MagicMock(path=tmp_path / "ignored")
    bars = [[1_800_000_000, 1, 1, 1, 1, 10]]
    replies = iter([(503, []), (200, bars), (429, []), (200, []), (200, bars)])

    def handle(request: httpx.Request) -> httpx.Response:
        code, rows = next(replies)
        return httpx.Response(
            code,
            json={"meta": {"base": {"address": A}}, "data": {"attributes": {"ohlcv_list": rows}}},
        )

    with httpx.Client(
        transport=httpx.MockTransport(handle), base_url="https://example.invalid"
    ) as client:
        feed = GeckoTerminalOhlcvClient(client=client)
        trace.bind(feed, j)

        def fetch() -> None:
            data = feed.candles(A, POOL, "1m", now=1_800_000_100)
            trace.poll(j, A, POOL, "1m", "returned", bars=data, cached=feed.last_call_cache_hit)

        fetch()
        trace.poll(j, A, POOL, "1m", "returned", cached=True)
        trace.http(j, A, POOL, "5m", 1)
        with pytest.raises(OhlcvError):
            fetch()
        fetch()
        fetch()
    trace._queue.join()
    result: Any = report(tmp_path)
    row = result["tokens"][0]
    assert result["segments"] == 1
    assert row["fetch_starts"] == {"events": 4, "gaps": 3, "median_s": 60, "p95_s": 60}
    assert row["http_attempts"] == {"events": 5, "gaps": 4, "median_s": 59, "p95_s": 60}
    assert row["successful_returns"] == {"events": 3, "gaps": 2, "median_s": 89, "p95_s": 118}
    assert row["nonempty_returns"] == {"events": 2, "gaps": 1, "median_s": 178, "p95_s": 178}
    assert row["cache_hits"] == 1
    assert row["empty_returns"] == row["retry_attempts"] == 1
    assert row["recording_interruptions"] == 0


def test_bounded_daily_window(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PAPER_BREAKOUT_DIAGNOSTICS", "true")
    monkeypatch.setenv("LIVE_TRADING_ENABLED", "false")
    base = 1_800_000_000
    monkeypatch.setenv("PAPER_BREAKOUT_WINDOW_START", str(base))
    clock = MagicMock()
    monkeypatch.setattr(trace, "time", clock)
    journal = MagicMock(path=tmp_path / "ignored")
    for delta in (-1, 0, 86_399, 86_400):
        clock.time_ns.return_value = (base + delta) * 10**9
        clock.monotonic_ns.return_value = delta * 10**9
        trace.http(journal, A, POOL, "1m", 1)
    for invalid in ("", "-1", "invalid", "9" * 200):
        monkeypatch.setenv("PAPER_BREAKOUT_WINDOW_START", invalid)
        clock.time_ns.return_value = base * 10**9
        trace.http(journal, A, POOL, "1m", 1)
    trace._queue.join()
    result: Any = report(tmp_path)
    assert result["first_observed_ms"] == base * 1000
    assert result["last_observed_ms"] == (base + 86_399) * 1000
    assert result["tokens"][0]["fetch_starts"]["events"] == 2


def test_missing_invalid_and_incomplete_inputs(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        report(tmp_path)
    write(tmp_path, [event(10)])
    assert report(tmp_path, start_ms=0, end_ms=10000)["tokens"] == []
    for bad in (b'{"partial":', b"{}\n", b" " * 32769 + b"\n"):
        (tmp_path / FILE).write_bytes(bad)
        with pytest.raises((ValueError, KeyError)):
            report(tmp_path)
    for fields in ({"cached": None, "event": "returned"}, {"frame": "5m"}, {"attempt": False}):
        write(tmp_path, [event(10, **fields)])
        with pytest.raises(ValueError):
            report(tmp_path)
