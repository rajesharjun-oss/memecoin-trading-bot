from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from solders.keypair import Keypair
from test_dashboard import _settings
from test_forward_performance import _revalidation

from memecoin_bot.constants import MARKET_POLICY_VERSION
from memecoin_bot.journal import TradeJournal
from memecoin_bot.paper import PaperTradingService
from memecoin_bot.strategy import StrategyDecision
from memecoin_bot.virtual_bank import VirtualBankError, VirtualRpc
from memecoin_bot.virtual_run import RunJournal, run_status, verify_fill


def test_virtual_rpc_forbids_submission_and_unprepared_simulation() -> None:
    with VirtualRpc("https://example.invalid", Keypair().pubkey()) as base:
        for method in ("sendTransaction", "sendBundle", "requestAirdrop", "simulateTransaction"):
            with pytest.raises(VirtualBankError):
                base.call(method, [])
        assert not base.request_counts()


def test_source_and_study_are_isolated_and_cursor_is_idempotent(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    path = tmp_path / "study" / "matched.db"
    path.parent.mkdir()
    rpc = VirtualRpc("https://example.invalid", Keypair().pubkey())
    with rpc, TradeJournal(s.state_path) as source:
        with pytest.raises(ValueError, match="independent"):
            RunJournal(s.state_path, source, rpc)
        source.record_strategy_decision(
            StrategyDecision(
                "mint",
                40,
                "observe",
                ("market",),
                {"decision_cycle_id": "cycle", "market_policy_version": MARKET_POLICY_VERSION},
            ),
            action="observed",
        )
        with RunJournal(path, source, rpc) as owned:
            assert isinstance(owned, RunJournal)
            owned.set_runtime_state("virtual_cursor", {"rowid": 0})
            paper = cast(
                PaperTradingService, None
            )  # An observed candidate must never call execution.
            owned.batch(s, paper)
            owned.batch(s, paper)
            assert run_status(owned)["decisions"] == 1
            assert run_status(owned)["first_fill"] is None
            assert source.runtime_state("virtual_cursor") is None
            assert not source.paper_fills()
            owned.set_runtime_state("virtual_cursor", {"rowid": 1, "id": "changed"})
            with pytest.raises(ValueError, match="Source paper journal changed"):
                owned.batch(s, paper)


@pytest.mark.parametrize("confirmed", [True, False])
def test_paired_fill_has_one_costed_ledger_entry_and_atomic_final_checkpoint(
    tmp_path: Path,
    confirmed: bool,
) -> None:
    s = _settings(tmp_path)
    path = tmp_path / "study" / "run.db"
    path.parent.mkdir()
    rpc = VirtualRpc("https://example.invalid", Keypair().pubkey())
    with rpc, TradeJournal(s.state_path) as source, RunJournal(path, source, rpc) as journal:
        assert isinstance(journal, RunJournal)
        rpc.proof = {
            "passes": 2,
            "mint": "mint",
            "token_out_atomic": 1_000,
            "input_lamports": 100_000,
            "bank_fee_lamports": 5_000,
            "bank_rent_lamports": 2_000_000,
            "virtual_payer_before": 10_000_000,
            "virtual_payer_after": 7_895_000,
        }
        evidence: dict[str, Any] = dict(_revalidation())
        epoch = int(datetime.now(UTC).timestamp())
        evidence["decision_as_of"] = epoch
        evidence["latest_closed_candle_at"]["15m"] = epoch - 900
        evidence["candle_signals"]["15m"]["confirmed"] = confirmed
        execution: dict[str, Any] = {
            "quote_in_amount": 100_000,
            "ata_rent_lamports": 2_000_000,
            "explicit_cost_lamports": 2_055_000,
        }
        journal._connection.execute(
            "INSERT INTO virtual_opportunity VALUES "
            "(1, 'now','cycle','mint','eligible',1,'pending',NULL,NULL)"
        )
        journal.seq = 1
        kw: dict[str, Any] = dict(
            position_id="position",
            mint="mint",
            entry_lamports=2_155_000,
            token_amount=990,
            simulated_units=12_000,
            starting_lamports=10_000_000,
            execution=execution,
            entry_guard=lambda: execution.update(entry_revalidation=evidence),
        )
        with pytest.raises(VirtualBankError):
            journal.open_paper_position(**{**kw, "token_amount": 1_001})
        journal.open_paper_position(**kw)
        report = run_status(journal)
        assert report["baseline_fills"] == 1 and report["alternative_fills"] == int(confirmed)
        assert report["closed_net_lamports"] == {"current": None, "with_15m": None}
        assert (
            report["first_fill"]["verified"] and report["first_fill"]["ledger_tokens_atomic"] == 990
        )
        assert len(journal.paper_fills()) == 1 and not source.paper_fills()
        journal.close_paper_position("position", 2_000_000, exit_reason="stop_loss")
        closed = run_status(journal)
        assert closed["closed_positions"] == {"current": 1, "with_15m": int(confirmed)}
        assert closed["closed_net_lamports"] == {
            "current": -155_000,
            "with_15m": -155_000 if confirmed else None,
        }
        journal._connection.execute("UPDATE paper_fills SET output_amount=1")
        with pytest.raises(VirtualBankError, match="reconciliation"):
            verify_fill(journal, "position")
