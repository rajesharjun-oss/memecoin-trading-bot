from __future__ import annotations

import json
import time
from dataclasses import replace
from pathlib import Path
from queue import Full
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from solders.pubkey import Pubkey

from memecoin_bot import breakout_log as trace
from memecoin_bot import pattern_signals as ps
from memecoin_bot import strategy_lab as lab
from memecoin_bot.journal import TradeJournal
from memecoin_bot.market_data import TokenMarket
from memecoin_bot.ohlcv import GeckoTerminalOhlcvClient, OhlcvError, OhlcvRateLimited
from memecoin_bot.strategy import StrategyDecision
from memecoin_bot.strategy_lab import Candle

MINT = str(Pubkey.new_unique())
POOL = str(Pubkey.new_unique())
AT = 1800000000


def window() -> list[Candle]:
    return [
        Candle(
            AT - i * 60,
            2,
            3,
            1,
            2,
            5,
            50000,
            1,
            source="geckoterminal_pool_trades",
            first_fetched_at=AT - (i - 1) * 60,
            first_observed_values_at=AT - (i - 1) * 60,
        )
        for i in range(11, 0, -1)
    ]


@pytest.mark.parametrize(
    ("changes", "code", "field"),
    [
        ({"source": "other", "revision_detected_at": AT}, "wrong_source", None),
        ({"opened_at": AT - 1}, "misaligned_open", None),
        ({"opened_at": AT}, "not_closed", None),
        ({"revision_detected_at": AT, "open": float("nan")}, "revision_detected", None),
        *[
            ({key: float("inf")}, "non_finite", key)
            for key in ("open", "high", "low", "close", "volume_delta_usd")
        ],
        ({"low": 0}, "nonpositive_low", None),
        ({"open": 0.1}, "low_above_body", None),
        ({"close": 5}, "high_below_body", None),
        ({"volume_delta_usd": -1}, "negative_volume", None),
    ],
)
def test_first_failed_check_matches_frozen_signal(
    changes: dict[str, Any], code: str, field: str | None
) -> None:
    bars = window()
    bars[2] = replace(bars[2], **changes)
    bars[3] = replace(bars[3], source="untrusted")
    assert ps.pattern_signal("breakout_1m", bars, AT, 1).status == "invalid_or_revised_candle"
    assert trace.first_failure(bars, AT) == trace.Failure(code, bars[2].opened_at, field)
    assert trace.first_failure(bars[:10], AT) is None
    assert trace.first_failure(bars + window(), AT) is None


@pytest.fixture
def enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PAPER_BREAKOUT_DIAGNOSTICS", "true")
    monkeypatch.setenv("LIVE_TRADING_ENABLED", "false")


def events(folder: Path, role: str) -> list[dict[str, Any]]:
    trace._queue.join()
    path = folder / f"breakout-{role}.jsonl"
    return [json.loads(s) for s in path.read_text().splitlines()] if path.exists() else []


@pytest.mark.parametrize("status", ["invalid_or_revised_candle", "stale"])
def test_decision_is_unchanged_under_trace_and_full_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: None, status: str
) -> None:
    bars = window()
    if status == "stale":
        bars = [replace(b, opened_at=b.opened_at - 180) for b in bars]
    else:
        bars[1] = replace(bars[1], revision_detected_at=AT - 1)
    dec = StrategyDecision(
        MINT,
        0,
        "observe",
        (),
        {
            "market_gate_verdict": "eligible",
            "pool": POOL,
            "source_seq": 37,
            "decision_as_of": AT,
            "sensitive": "never record this",
        },
    )
    settings = MagicMock(strategy_min_liquidity_usd=1, live_trading_enabled=False)
    monkeypatch.setattr(ps, "has_signal_evidence", lambda _: True)
    monkeypatch.setattr(ps, "load_verified_candles", lambda *a, **kw: bars)
    with TradeJournal(tmp_path / "study.sqlite3") as j:
        monkeypatch.delenv("PAPER_BREAKOUT_DIAGNOSTICS")
        result = ps.assess("breakout_1m", dec, settings, j)
        assert result == (status, None) and not events(tmp_path, "decisions")
        monkeypatch.setenv("PAPER_BREAKOUT_DIAGNOSTICS", "true")
        assert ps.assess("breakout_1m", dec, settings, j) == result
        (row,) = events(tmp_path, "decisions")
        assert (row["seq"], row["as_of"], row["pool"], row["signal"]) == (37, AT, POOL, status)
        assert "never record" not in str(row)
        if status == "stale":
            assert row["condition"] == "latest_too_old"
            assert row["latest_open"] == AT - 240
        else:
            assert row["condition"] == "revision_detected" and row["revision_at"] == AT - 1
        monkeypatch.setattr(trace, "_drops", 0)
        monkeypatch.setattr(trace._queue, "put_nowait", MagicMock(side_effect=Full))
        assert ps.assess("breakout_1m", dec, settings, j) == result
        assert trace._drops == 1


def test_log_failure_and_live_flags_do_not_escape(
    tmp_path: Path, enabled: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    with TradeJournal(tmp_path / "journal.sqlite3") as j:
        monkeypatch.setenv("LIVE_TRADING_ENABLED", "true")
        trace.cycle_end(j, False)
        monkeypatch.setenv("LIVE_TRADING_ENABLED", "false")
        monkeypatch.setattr(trace, "LIVE_EXECUTION_LOCKED", False)
        trace.cycle_end(j, False)
        monkeypatch.setattr(trace, "LIVE_EXECUTION_LOCKED", True)
        assert not events(tmp_path, "collector")
        monkeypatch.setattr(trace, "_drops", 0)
        monkeypatch.setattr(trace, "_append", MagicMock(side_effect=OSError("sensitive")))
        trace.cycle_end(j, True)
        assert not events(tmp_path, "collector")
        assert trace._drops == 1


def test_skipped_poll_preserves_zero_and_unknown_activity(tmp_path: Path, enabled: None) -> None:
    with TradeJournal(tmp_path / "journal.sqlite3") as j:
        market = TokenMarket(
            MINT,
            None,
            None,
            None,
            POOL,
            "1",
            "2000",
            "35",
            None,
            None,
            activity_5m_receipt=(AT * 1000, 0, 0),
        )
        trace.plan(j, [], [MINT], {MINT: market}, False)
        trace.plan(
            j, [(MINT, ("1m",))], [MINT], {MINT: replace(market, activity_5m_receipt=None)}, True
        )
        trace.cycle_end(j, True)
        a, b, end = events(tmp_path, "collector")
        assert a["selected_1m"] == [] and a["dex_rolling_5m"][0][2] == [AT * 1000, 0, 0]
        assert b["backoff"] and b["dex_rolling_5m"][0][2] is None
        assert end["rate_limited"]


def test_collector_observes_one_request_and_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: None
) -> None:
    now = int(time.time()) // 60 * 60 - 60
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.method)
        return httpx.Response(
            200,
            json={
                "meta": {"base": {"address": MINT}},
                "data": {"attributes": {"ohlcv_list": [[now, 1, 1, 1, 1, 10]]}},
            },
        )

    dex = MagicMock()
    dex.return_value.__enter__.return_value.tokens.return_value = {}
    monkeypatch.setattr(lab, "DexScreenerClient", dex)
    monkeypatch.setattr(lab, "fetch_research_pool_markets", lambda _: [])
    with httpx.Client(
        transport=httpx.MockTransport(handler), base_url="https://example.invalid"
    ) as client:
        monkeypatch.setattr(
            lab, "GeckoTerminalOhlcvClient", lambda: GeckoTerminalOhlcvClient(client=client)
        )
        with TradeJournal(tmp_path / "journal.sqlite3") as j:
            j.upsert_discovery_candidate(
                mint=MINT,
                source_program="test",
                audit_status="blocked",
                audit_summary=None,
                top10_concentration_bps=None,
                decimals=6,
                market={"pair_address": POOL, "price_usd": "1"},
            )
            result = lab.collect_market_snapshots(j, limit=1)
            assert result["authentic_candles_refreshed"] == 1
            assert len(j.pool_candles(MINT, POOL, "1m")) == 1
    assert requests == ["GET"]
    rows = events(tmp_path, "collector")
    assert [row["event"] for row in rows] == [
        "plan",
        "selected",
        "dispatch",
        "response",
        "returned",
        "stored",
        "cycle_end",
    ]
    assert rows[3]["status"] == 200 and rows[-2]["recent_opens"] == [now]
    assert "example.invalid" not in str(rows)


@pytest.mark.parametrize("status", [0, 429, 500])
def test_http_failures_preserve_exception_and_attempts(
    tmp_path: Path, enabled: None, status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if status == 0:
            raise httpx.ConnectTimeout("unlogged")
        return httpx.Response(status, text="unlogged")

    monkeypatch.setattr(time, "sleep", lambda _: None)
    with (
        TradeJournal(tmp_path / "study.sqlite3") as j,
        httpx.Client(
            base_url="https://example.invalid", transport=httpx.MockTransport(handler)
        ) as client,
    ):
        api = GeckoTerminalOhlcvClient(client=client)
        trace.bind(api, j)
        with pytest.raises(OhlcvRateLimited if status == 429 else OhlcvError):
            api.candles(MINT, POOL, "1m", max_attempts=2)
        trace.poll(j, MINT, POOL, "1m", "returned", cached=True)
        rows = events(tmp_path, "collector")
        attempts = 1 if status == 429 else 2
        assert [e["status"] for e in rows if e["event"] == "response"] == [status] * attempts
        assert [e["attempt"] for e in rows if e["event"] == "dispatch"] == list(
            range(1, attempts + 1)
        )
        assert rows[-1]["cached"] and "unlogged" not in str(rows)


def test_log_rotation_and_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: None
) -> None:
    with TradeJournal(tmp_path / "study.sqlite3") as j:
        trace.poll(j, MINT, "https://example.invalid", "1m", "selected")
        trace.poll(j, MINT, POOL, "5m", "selected")
        assert not events(tmp_path, "collector")
        monkeypatch.setattr(trace, "_MAX_BYTES", 1)
        trace.cycle_end(j, False)
        trace.cycle_end(j, True)
        (current,) = events(tmp_path, "collector")
        assert current["rate_limited"]
        assert not json.loads((tmp_path / "breakout-collector.previous.jsonl").read_text())[
            "rate_limited"
        ]


def test_empty_cycle_records_no_scheduled_poll(tmp_path: Path, enabled: None) -> None:
    with TradeJournal(tmp_path / "empty.sqlite3") as j:
        assert lab.collect_market_snapshots(j) == {"collected": 0, "tracked": 0}
        start, end = events(tmp_path, "collector")
        assert start["candidates"] == start["selected_1m"] == []
        assert end["event"] == "cycle_end"


def test_closing_time_and_priority_boundary() -> None:
    bars = window()
    assert trace.first_failure(bars, AT) is None
    assert ps.pattern_signal("breakout_1m", bars, AT + 120, 1).status == "no_breakout"
    assert ps.pattern_signal("breakout_1m", bars, AT + 121, 1).status == "stale"
    bars[0] = replace(bars[0], revision_detected_at=AT)
    assert ps.pattern_signal("breakout_1m", bars, AT + 121, 1).status == "invalid_or_revised_candle"
    assert trace.first_failure(bars, AT + 121) == trace.Failure(
        "revision_detected", bars[0].opened_at
    )
