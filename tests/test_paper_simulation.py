from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from solders.transaction import VersionedTransaction
from test_dashboard import _settings

from memecoin_bot.journal import TradeJournal
from memecoin_bot.paper import PaperTradingService
from memecoin_bot.paper_comparison import _simulation_failure
from memecoin_bot.paper_simulation import transaction_failure_action
from memecoin_bot.rpc import RpcClient
from memecoin_bot.strategy import StrategyDecision, attempt_paper_entry
from memecoin_bot.transaction import TransactionError, _simulation_units


@pytest.mark.parametrize(
    ("err", "code"),
    [
        ("AccountNotFound", "account_not_found"),
        ("InsufficientFundsForFee", "insufficient_fee_balance"),
        ("ProgramAccountNotFound", "program_account_not_found"),
        ({"InstructionError": [1, {"Custom": 1}]}, "instruction_error"),
        ("unknown provider detail", "rpc_simulation_error"),
    ],
)
def test_paper_simulation_reason_survives_recording_without_provider_text(
    tmp_path: Path, err: object, code: str
) -> None:
    settings = _settings(tmp_path)
    calls = []

    def call(method: str, params: list[Any], *, attempts: int) -> dict[str, object]:
        assert params[1]["sigVerify"] is True and attempts == 1
        calls.append(method)
        return {"value": {"err": err, "unitsConsumed": 0, "logs": ["private AccountNotFound"]}}

    def open_paper(**_: Any) -> None:
        _simulation_units(
            cast(RpcClient, SimpleNamespace(call=call)), VersionedTransaction.default()
        )

    decision = StrategyDecision("fixture", 84, "eligible", ("eligible",))
    with TradeJournal(settings.state_path) as journal:
        action, opened = attempt_paper_entry(
            settings=settings,
            paper=cast(PaperTradingService, SimpleNamespace(open=open_paper)),
            journal=journal,
            decision=decision,
        )
        journal.record_strategy_decision(decision, action=action)
        saved = journal.strategy_decisions(limit=1)[0]
        assert opened is None and saved["paper_position_id"] is None
        assert journal.paper_positions() == []
        assert (
            journal.paper_cash_lamports(settings.paper_starting_lamports)
            == settings.paper_starting_lamports
        )
    assert calls == ["simulateTransaction"]
    assert saved["action"] == f"simulation_failed:TransactionError:{code}"
    assert _simulation_failure(str(saved["action"])) == code


def test_historical_and_local_errors_do_not_acquire_an_unproven_rpc_cause() -> None:
    original = "simulation_failed:TransactionError"
    assert (
        transaction_failure_action(TransactionError("Unexpected setup instruction program"))
        == original
    )
    assert _simulation_failure(original) == "TransactionError"
    assert _simulation_failure(original + ":untrusted detail") == "TransactionError"
