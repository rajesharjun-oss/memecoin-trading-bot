from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from threading import Event, Thread
from typing import Any, Self, cast

import pytest
from fastapi.testclient import TestClient
from test_dashboard import _settings
from test_forward_performance import _closed, _revalidation

from memecoin_bot import dashboard, paper_comparison
from memecoin_bot.cli import build_parser
from memecoin_bot.config import Settings
from memecoin_bot.dashboard import create_dashboard_app
from memecoin_bot.journal import TradeJournal
from memecoin_bot.paper_comparison import _confirmed_15m, compare_paper_strategies


def test_paired_attribution_uses_identical_costed_fills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    end = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)

    class Clock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:
            return cls.fromtimestamp((end + timedelta(minutes=2)).timestamp(), tz)

    monkeypatch.setattr(paper_comparison, "datetime", Clock)
    with TradeJournal(settings.state_path) as journal:
        for pid, credit, initial_pass, fill_pass, costed in [
            ("both", 106_000, True, True, True),
            ("initial_skip", 95_000, False, True, True),
            ("final_skip", 98_000, True, False, True),
            ("no_cost_evidence", 150_000, True, True, False),
        ]:
            final = _revalidation()
            tick = int(str(final["decision_as_of"]))
            cast(dict[str, Any], final["latest_closed_candle_at"])["15m"] = tick - 900
            cast(dict[str, Any], final["candle_signals"])["15m"]["confirmed"] = fill_pass
            _closed(
                journal,
                pid,
                exit_lamports=credit,
                action="paper_opened",
                revalidation=final,
                mark_values=(100_000,),
                costed_exit=costed,
            )
            # Attach the autonomous cycle and the original decision-time signal to the fixture.
            journal._connection.execute(
                """UPDATE strategy_decisions SET evidence_json=json_set(evidence_json,
                   '$.decision_cycle_id','cycle','$.decision_as_of',?,
                   '$.latest_closed_candle_at',json_object('15m',?),
                   '$.candle_signals."15m".confirmed',json(?)) WHERE paper_position_id=?""",
                (tick, tick - 900, "true" if initial_pass else "false", pid),
            )
    report = compare_paper_strategies(settings, end=end)
    assert report["decisions"] == report["distinct_mints"] == report["baseline_eligible"] == 4
    assert report["alternative_eligible"] == 3
    assert report["baseline"]["trades"] == 3
    assert report["alternative"]["trades"] == 1
    assert report["entries_without_comparable_close"] == 1
    assert report["skip_counts"] == {"additional_15m_gate": 1, "additional_15m_gate_at_fill": 1}
    assert report["baseline"]["net_pnl_lamports"] == -1000
    assert report["alternative"]["net_pnl_lamports"] == 6000
    assert report["alternative_net_per_opportunity_lamports"] == 2000
    assert report["paired_net_difference_lamports"] == 7000
    assert report["baseline"]["max_closed_trade_drawdown_pct"] > 0
    assert compare_paper_strategies(settings, end=end) == report
    earlier = compare_paper_strategies(settings, end=end - timedelta(hours=1))
    assert earlier["decisions"] == 0 and earlier["paired_net_difference_lamports"] is None
    with TradeJournal(settings.state_path) as journal:
        journal._connection.execute(
            """UPDATE strategy_decisions SET evidence_json=json_set(
               evidence_json, '$.candle_signals."15m".confirmed', json('false'))"""
        )
    cash = compare_paper_strategies(settings, end=end)
    assert cash["alternative"]["trades"] == 0
    assert cash["alternative"]["win_rate_pct"] is None
    assert cash["alternative_matched_net_lamports"] == 0
    assert cash["paired_net_difference_lamports"] == 1000


@pytest.mark.parametrize("age", [899, 2701])
def test_alternative_requires_closed_fresh_point_in_time_candle(age: int) -> None:
    now = datetime.now(UTC)
    evidence = {
        "candle_signals": {"15m": {"status": "ready", "confirmed": True}},
        "latest_closed_candle_at": {"15m": int(now.timestamp()) - age},
        "decision_as_of": int(now.timestamp()),
    }
    assert not _confirmed_15m(evidence, now)
    assert not _confirmed_15m(evidence, now - timedelta(hours=1))


def test_empty_window_lock_and_utc_bounds(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    with TradeJournal(settings.state_path):
        pass
    result = compare_paper_strategies(settings)
    assert result["status"] == "no_verified_closed_trades"
    assert result["baseline"]["expectancy_pct"] is None
    assert result["alternative_matched_net_lamports"] is None
    with pytest.raises(ValueError, match="paper mode"):
        compare_paper_strategies(replace(settings, live_trading_enabled=True))
    with pytest.raises(ValueError, match="completed UTC hour"):
        compare_paper_strategies(settings, end=datetime.now(UTC) + timedelta(days=1))
    with pytest.raises(ValueError, match="hours"):
        compare_paper_strategies(settings, hours=169)
    assert build_parser().parse_args(["paper-compare"]).hours == 24


def test_window_streams_evidence_without_a_payload_sort(tmp_path: Path) -> None:
    with TradeJournal(tmp_path / "fixture.db") as journal:
        plan = journal._connection.execute(
            "EXPLAIN QUERY PLAN " + paper_comparison._DECISION_WINDOW_SQL, ("2026", "2027")
        ).fetchall()
    details = " ".join(row[3] for row in plan)
    assert "USING COVERING INDEX" in details
    assert "USE TEMP B-TREE FOR ORDER BY" not in details


def test_simulation_failure_labels_only_expose_known_codes() -> None:
    label = paper_comparison._simulation_failure
    assert label("simulation_failed:PaperExecutionError:stale_route") == "stale_route"
    assert label("simulation_failed:PaperExecutionError:unstructured text") == "PaperExecutionError"
    assert label("simulation_failed:JupiterError") == "JupiterError"
    assert label("simulation_failed:unstructured text") == "unspecified"


def test_dashboard_comparison_requires_session_and_csrf(tmp_path: Path) -> None:
    app = create_dashboard_app(_settings(tmp_path), "test-pairing-code")
    path = "/api/strategy-lab/paper-comparison"
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.post(path).status_code == 401
        response = client.post("/api/auth/pair", json={"code": "test-pairing-code"})
        assert response.status_code == 200
        assert client.post(path).status_code == 403
        read = client.post(path, headers={"X-CSRF-Token": response.json()["csrf_token"]})
        assert read.status_code == 200 and read.json()["paper_only"] is True


def test_dashboard_allows_only_one_comparison_at_a_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_dashboard_app(_settings(tmp_path), "test-code")
    entered, finish = Event(), Event()

    def slow_report(_: Settings) -> dict[str, Any]:
        entered.set()
        assert finish.wait(10)
        return {"paper_only": True}

    monkeypatch.setattr(dashboard, "compare_paper_strategies", slow_report)
    monkeypatch.setattr(app.state.security, "reserve_backtest", lambda: None)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        token = client.post("/api/auth/pair", json={"code": "test-code"}).json()["csrf_token"]
        headers = {"X-CSRF-Token": token}
        path = "/api/strategy-lab/paper-comparison"
        responses: list[int] = []

        def run() -> None:
            responses.append(client.post(path, headers=headers).status_code)

        first = Thread(target=run)
        first.start()
        try:
            assert entered.wait(10)
            assert client.post(path, headers=headers).status_code == 429
        finally:
            finish.set()
            first.join(timeout=10)
        assert responses == [200]
        assert client.post(path, headers=headers).status_code == 200
