import json
from collections.abc import Iterator
from contextlib import ExitStack
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from solders.keypair import Keypair
from solders.pubkey import Pubkey
from test_dashboard import _settings

from memecoin_bot.config import Settings
from memecoin_bot.constants import WSOL_MINT
from memecoin_bot.execution import paper_swap_input_lamports
from memecoin_bot.journal import TradeJournal
from memecoin_bot.jupiter import JupiterClient
from memecoin_bot.memecoin_universe import PAPER_UNIVERSE_ID
from memecoin_bot.models import RouteQuote, TradeReport, TradeResult
from memecoin_bot.ohlcv import PoolCandle
from memecoin_bot.paper import PaperTradingError
from memecoin_bot.pattern_run import (
    CARRIED_BREAKER,
    Arm,
    PatternJournal,
    PatternPaper,
    report,
    settings_for_run,
)
from memecoin_bot.pattern_signals import ENTRY_CAP, PATTERNS, STARTING_CASH, Pattern, pattern_signal
from memecoin_bot.service import TradingService
from memecoin_bot.strategy import confirm_candidate_candles, evaluate_candidate
from memecoin_bot.strategy_lab import Candle
from memecoin_bot.virtual_bank import VirtualRpc
from memecoin_bot.worker_lock import exclusive_worker_lock


def candles(frame: str, at: int, offset: int = 1) -> list[Candle]:
    period = 60 if frame == "1m" else 300
    count = 11 if frame == "1m" else 11 + offset
    last = (at // period - 1) * period
    rows = []
    for i in range(count):
        ts = last - (count - 1 - i) * period
        c = Candle(
            ts,
            9,
            10,
            8,
            9,
            100,
            100_000,
            1,
            "geckoterminal_pool_trades",
            first_fetched_at=ts + period,
            first_observed_values_at=ts + period,
        )
        if i == 10:
            c = replace(c, high=13, close=12, volume_delta_usd=150)
        if i > 10:
            c = replace(c, open=12, high=13, low=10 if i == count - 1 else 11, close=12)
        rows.append(c)
    return rows


@pytest.mark.parametrize("offset", [1, 2, 3])
def test_confirmed_first_retest_window(offset: int) -> None:
    at = 1_800_000_000
    bars = candles("5m", at, offset)
    assert pattern_signal("pullback_5m", bars, at, 1000).breakout == bars[10].opened_at
    bars[-1] = replace(bars[-1], close=10)
    assert pattern_signal("pullback_5m", bars, at, 1000).status != "triggered"


def test_repeated_or_late_retest_is_not_a_new_signal() -> None:
    at = 1_800_000_000
    bars = candles("5m", at, 3)
    bars[-2] = replace(bars[-2], low=10)
    assert pattern_signal("pullback_5m", bars, at, 1000).status != "triggered"
    assert pattern_signal("pullback_5m", candles("5m", at, 4), at, 1000).status != "triggered"


@pytest.mark.parametrize(
    "defect",
    [
        "gap",
        "future",
        "late_fetch",
        "revised",
        "proxy",
        "thin",
        "nan",
        "equal_close",
        "equal_volume",
        "stale",
    ],
)
def test_breakout_requires_volume_closed_contiguous_known_bars(defect: str) -> None:
    at = 1_800_000_000
    bars = candles("1m", at)
    assert pattern_signal("breakout_1m", bars, at, 1000).status == "triggered"
    if defect == "gap":
        bars[4] = replace(bars[4], opened_at=bars[3].opened_at)
    if defect == "future":
        at -= 1
    if defect == "late_fetch":
        bars[0] = replace(bars[0], first_observed_values_at=at + 1)
    if defect == "revised":
        bars[0] = replace(bars[0], revision_detected_at=at)
    if defect == "proxy":
        bars[0] = replace(bars[0], source="legacy_snapshot_proxy")
    if defect == "thin":
        bars[-1] = replace(bars[-1], liquidity_usd=999)
    if defect == "nan":
        bars[-1] = replace(bars[-1], high=float("nan"))
    if defect == "equal_close":
        bars[-1] = replace(bars[-1], close=10)
    if defect == "equal_volume":
        bars[-1] = replace(bars[-1], volume_delta_usd=100)
    if defect == "stale":
        at += 121
    assert pattern_signal("breakout_1m", bars, at, 1000).status != "triggered"


def test_cap_includes_costs_and_rejects_live_mode(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    with pytest.raises(ValueError, match="Locked paper"):
        settings_for_run(replace(s, live_trading_enabled=True), s.state_path)
    s = settings_for_run(s, s.state_path)
    costs = (
        s.paper_execution_network_fee_lamports
        + s.paper_execution_priority_fee_lamports
        + s.paper_execution_ata_rent_lamports
    )
    assert s.paper_starting_lamports == STARTING_CASH
    assert paper_swap_input_lamports(s, 10 * STARTING_CASH) + costs <= ENTRY_CAP


class Routes:
    def __init__(self, rpc: VirtualRpc, settings: Settings) -> None:
        self.rpc, self.settings = rpc, settings
        self.extra_rent = 0

    def buy(self, *, mint: str, lamports: int, **_: object) -> TradeReport:
        rent = self.settings.paper_execution_ata_rent_lamports + self.extra_rent
        self.rpc.proof = dict(
            passes=2,
            mint=mint,
            token_out_atomic=1_000_000,
            input_lamports=lamports,
            bank_rent_lamports=rent,
            bank_fee_lamports=5000,
            virtual_payer_before=self.rpc.cash,
            virtual_payer_after=self.rpc.cash - lamports - rent - 5000,
        )
        q = RouteQuote(
            WSOL_MINT, mint, lamports, 1_000_000, 1, "test", 0, {"swapUsdValue": "1"}, "v2-build"
        )
        return TradeReport("fixture", None, q, TradeResult(None, 100, False, None, rent))

    def router_quote(self, mint: str, out: str, amount: int, **_: object) -> RouteQuote:
        return RouteQuote(
            mint, out, amount, amount * 3, 1, "test", 0, {"swapUsdValue": "1"}, "v2-build"
        )


@pytest.fixture
def experiment(tmp_path: Path) -> Iterator[tuple[TradeJournal, list[Arm], list[Routes]]]:
    with ExitStack() as stack:
        source = stack.enter_context(TradeJournal(tmp_path / "source.db"))
        health = dict(
            state="running",
            running=True,
            run_id="test",
            last_completed_run_id="test",
            last_completed_at=datetime.now(UTC).isoformat(),
            last_result={},
        )
        source.set_runtime_state("paper_watchdog", health)
        arms = []
        routes = []
        for name in PATTERNS:
            path = tmp_path / "study" / (name + ".db")
            s = settings_for_run(_settings(tmp_path), path)
            key = Keypair()
            rpc = VirtualRpc(s.rpc_url, key.pubkey())
            stack.callback(rpc.close)
            journal = PatternJournal(path, source, rpc)
            stack.callback(journal.close)
            journal.prepare()
            journal.set_runtime_state(
                "paper_campaign",
                {
                    "mode": "forward_paper_only",
                    "status": "active",
                    "memecoin_universe_id": PAPER_UNIVERSE_ID,
                },
            )
            journal.set_runtime_state("paper_exit_monitor", health)
            route = Routes(rpc, s)
            paper = PatternPaper(
                settings=s,
                journal=journal,
                trading=cast(TradingService, route),
                jupiter=cast(JupiterClient, route),
                taker_pubkey=str(key.pubkey()),
            )
            paper.name = name
            arms.append(Arm(name, s, journal, paper))
            routes.append(route)
        yield source, arms, routes


def seed(source: TradeJournal, settings: Settings, name: Pattern, seq: int) -> tuple[Any, ...]:
    at = int(datetime.now(UTC).timestamp())
    mint = (
        "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"
        if name == "breakout_1m"
        else "9BB6NFEcjBCtnNLFko2FqVQBq8HHM13kCyYcdQbgpump"
    )
    pool = str(Pubkey.new_unique())
    market = dict(
        pair_address=pool,
        price_usd="10",
        liquidity_usd="100000",
        volume_24h_usd="500000",
        price_change_24h="15",
        pair_created_at=(at - 5000) * 1000,
    )
    source.upsert_discovery_candidate(
        mint=mint,
        source_program="test",
        audit_status="safe",
        audit_summary=None,
        top10_concentration_bps=1000,
        decimals=6,
        market=market,
    )
    frame = "1m" if name == "breakout_1m" else "5m"
    seconds = 60 if frame == "1m" else 300
    bars = candles(frame, at)
    for c in bars:
        source.record_market_snapshot(
            mint=mint,
            pool=pool,
            price_usd=str(c.close),
            liquidity_usd="100000",
            volume_24h_usd="500000",
            observed_at=c.opened_at + seconds - 1,
        )
    source.record_market_snapshot(
        mint=mint,
        pool=pool,
        price_usd="12",
        liquidity_usd="100000",
        volume_24h_usd="500000",
        observed_at=at,
    )
    source.record_pool_candles(
        [
            PoolCandle(
                mint,
                pool,
                frame,
                c.opened_at,
                str(c.open),
                str(c.high),
                str(c.low),
                str(c.close),
                str(c.volume_delta_usd),
            )
            for c in bars
        ],
        fetched_at=at,
    )
    candidate = next(c for c in source.discovery_candidates() if c["mint"] == mint)
    decision = confirm_candidate_candles(
        candidate, evaluate_candidate(candidate, settings), settings, source
    )
    assert decision.evidence["market_gate_verdict"] == "eligible"
    return (
        seq,
        datetime.now(UTC).isoformat(),
        mint,
        "cycle",
        decision.score,
        json.dumps({**decision.evidence, "decision_cycle_breakers": []}),
    )


def test_both_arms_open_and_exit_independently_after_costs(
    experiment: tuple[TradeJournal, list[Arm], list[Routes]],
) -> None:
    source, arms, _ = experiment
    rows = [seed(source, arms[0].settings, name, seq) for seq, name in enumerate(PATTERNS, 1)]
    for arm in arms:
        for row in rows:
            arm.journal.consume(arm.name, row, arm.settings, arm.paper)
            arm.journal.consume(arm.name, row, arm.settings, arm.paper)
        before = report(arm.journal)
        assert (before["decisions"], before["mints"], before["fills"], before["open"]) == (
            2,
            2,
            1,
            1,
        )
        fill = before["first_fill"]
        assert fill["verified"] and fill["ledger_debit"] <= ENTRY_CAP
        assert fill["mint"] == rows[PATTERNS.index(arm.name)][2]
        assert before["cash_lamports"] == STARTING_CASH - fill["ledger_debit"]
        arm.monitor("test-exits")
        after = report(arm.journal)
        assert after["closed"] == 1 and after["open"] == 0
        assert after["closed_net_lamports"] == after["cash_lamports"] - STARTING_CASH < 0
        original = rows[PATTERNS.index(arm.name)]
        duplicate = (3, original[1], original[2], "later_cycle", *original[4:])
        arm.journal.consume(arm.name, duplicate, arm.settings, arm.paper)
        assert report(arm.journal)["outcomes"].get("duplicate_signal") == 1
    assert not source.paper_positions()


def test_unexpected_fee_cannot_exceed_cap(
    experiment: tuple[TradeJournal, list[Arm], list[Routes]],
) -> None:
    source, arms, routes = experiment
    arm = arms[0]
    routes[0].extra_rent = ENTRY_CAP
    arm.journal.consume(arm.name, seed(source, arm.settings, arm.name, 1), arm.settings, arm.paper)
    result = report(arm.journal)
    assert result["signals"] == 1 and result["fills"] == 0
    assert result["cash_lamports"] == STARTING_CASH


def test_collector_handoff_blocks_new_paper_buys(
    experiment: tuple[TradeJournal, list[Arm], list[Routes]],
) -> None:
    _, (_, pullback), _ = experiment
    mint = "9BB6NFEcjBCtnNLFko2FqVQBq8HHM13kCyYcdQbgpump"
    with (
        exclusive_worker_lock(pullback.settings.state_path.with_name("collector-cutover")),
        pytest.raises(PaperTradingError, match="collector maintenance"),
    ):
        pullback.paper.open(mint=mint, lamports=1_000_000, slippage_bps=100)
    assert not pullback.journal.paper_fills()


def test_fresh_arm_keeps_loss_hold_and_records_out_of_scope_on_both_arms(
    experiment: tuple[TradeJournal, list[Arm], list[Routes]],
) -> None:
    source, (breakout, pullback), _ = experiment
    breakout.paper.entry_hold = CARRIED_BREAKER
    row = seed(source, breakout.settings, breakout.name, 1)
    breakout.journal.consume(breakout.name, row, breakout.settings, breakout.paper)
    assert report(breakout.journal)["outcomes"] == {f"circuit_breaker:{CARRIED_BREAKER}": 1}
    assert not breakout.journal.paper_positions()
    pyth = "HZ1JovNiVvGrGNiiYvEozEVgZ58xaU3RKwX8eACQBCt3"
    for arm in (breakout, pullback):
        arm.journal.consume(arm.name, (2, row[1], pyth, *row[3:]), arm.settings, arm.paper)
        assert report(arm.journal)["outcomes"]["outside_memecoin_universe"] == 1
        assert not arm.journal.rpc.proof
    pullback.journal.consume(
        pullback.name,
        seed(source, pullback.settings, pullback.name, 3),
        pullback.settings,
        pullback.paper,
    )
    assert report(pullback.journal)["first_fill"]["verified"]


@pytest.mark.parametrize("reason", ["stale", "source_breaker", "missing_breakers"])
def test_blocked_source_decision_never_requests_quote(
    experiment: tuple[TradeJournal, list[Arm], list[Routes]], reason: str
) -> None:
    source, arms, _ = experiment
    arm = arms[0]
    row = seed(source, arm.settings, arm.name, 1)
    evidence = json.loads(row[-1])
    if reason == "stale":
        evidence["decision_as_of"] -= 1000
    elif reason == "source_breaker":
        evidence["decision_cycle_breakers"] = ["paper_watchdog_unavailable"]
    else:
        del evidence["decision_cycle_breakers"]
    arm.journal.consume(arm.name, (*row[:-1], json.dumps(evidence)), arm.settings, arm.paper)
    assert not arm.journal.rpc.proof
    assert report(arm.journal)["cash_lamports"] == STARTING_CASH


def test_signal_change_during_quote_rolls_back(
    experiment: tuple[TradeJournal, list[Arm], list[Routes]], monkeypatch: pytest.MonkeyPatch
) -> None:
    source, arms, routes = experiment
    arm = arms[0]
    row = seed(source, arm.settings, arm.name, 1)
    buy = routes[0].buy

    def buy_after_new_bar(*, mint: str, lamports: int, **kw: object) -> TradeReport:
        result = buy(mint=mint, lamports=lamports, **kw)
        ev = json.loads(row[-1])
        bar = candles("1m", ev["decision_as_of"])[-1]
        source.record_pool_candles(
            [PoolCandle(mint, ev["pool"], "1m", bar.opened_at, "9", "13", "8", "9", "150")],
            fetched_at=int(datetime.now(UTC).timestamp()),
        )
        return result

    monkeypatch.setattr(routes[0], "buy", buy_after_new_bar)
    arm.journal.consume(arm.name, row, arm.settings, arm.paper)
    result = report(arm.journal)
    assert result["outcomes"] == {"decision_changed_before_entry": 1}
    assert result["cash_lamports"] == STARTING_CASH and result["first_fill"] is None
