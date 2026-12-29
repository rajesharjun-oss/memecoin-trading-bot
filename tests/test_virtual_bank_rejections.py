from typing import Any
from unittest.mock import patch

import pytest
from solders.hash import Hash
from solders.pubkey import Pubkey
from solders.transaction_status import (
    InstructionErrorCustom,
    InstructionErrorFieldless,
    TransactionErrorFieldless,
    TransactionErrorInstructionError,
)

from memecoin_bot.bank_rejection import bank_failure_action
from memecoin_bot.virtual_bank import VirtualBankError, VirtualRpc, _require_reconciled_output

PREFIX = "simulation_failed:VirtualBankError"


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        ({"value": False}, "router_blockhash_false"),
        ({"context": {"slot": 123}}, "router_blockhash_missing"),
        ({"value": None}, "router_blockhash_malformed"),
        ({"value": 0}, "router_blockhash_malformed"),
        ({"value": 1}, "router_blockhash_malformed"),
        ({"value": "true"}, "router_blockhash_malformed"),
        ({"value": {"provider": "untrusted"}}, "router_blockhash_malformed"),
        (None, "router_blockhash_malformed"),
        ([True], "router_blockhash_malformed"),
        # Only literal True reaches the next guard, where this fixture omits lookup metadata.
        ({"value": True}, "lookup_metadata"),
    ],
)
def test_router_validity_requires_boolean_true_before_snapshot(
    response: object, reason: str
) -> None:
    blockhash = str(Hash.default())
    build: dict[str, Any] = {
        "blockhashWithMetadata": {"blockhash": blockhash, "lastValidBlockHeight": 1},
        "swapInstruction": {"programId": "fixture", "accounts": []},
    }
    rpc = VirtualRpc("https://example.invalid", Pubkey.default())
    with rpc:
        rpc.cash = 10_000_000
        rpc.proof = {"passes": 1}
        with patch.object(rpc, "call", return_value=response) as request:
            with pytest.raises(VirtualBankError) as caught:
                rpc.prepare(build, "mint", 100_000)
            request.assert_called_once_with(
                "isBlockhashValid", [blockhash, {"commitment": "processed"}]
            )
        assert rpc.bank is None and rpc.proof == {} and rpc.cash == 10_000_000
    assert build["blockhashWithMetadata"]["blockhash"] == blockhash
    assert bank_failure_action(*caught.value.args) == f"{PREFIX}:{reason}"


@pytest.mark.parametrize(
    ("tokens", "difference", "reason"),
    [
        (1, 0, None),
        (1, 1, "payer_debit_above_expected"),
        (1, -1, "payer_debit_below_expected"),
        (0, 0, "zero_token_output"),
        (0, 1, "zero_token_output_and_payer_debit_above_expected"),
        (0, -1, "zero_token_output_and_payer_debit_below_expected"),
    ],
)
def test_debit_and_token_checks_are_both_required(
    tokens: int, difference: int, reason: str | None
) -> None:
    def check() -> None:
        _require_reconciled_output(
            tokens=tokens,
            payer_before=10_000_000,
            payer_after=7_895_000 - difference,
            input_lamports=100_000,
            fee_lamports=5_000,
            rent_lamports=2_000_000,
        )

    if reason is None:
        check()
    else:
        with pytest.raises(VirtualBankError) as caught:
            check()
        assert bank_failure_action(*caught.value.args) == f"{PREFIX}:{reason}"


def test_old_labels_stay_ambiguous_and_unrecognized_text_stays_private() -> None:
    assert bank_failure_action("Router blockhash is unavailable") == f"{PREFIX}:router_blockhash"
    assert (
        bank_failure_action("Virtual payer debit does not reconcile")
        == f"{PREFIX}:payer_debit_mismatch"
    )
    assert bank_failure_action("Virtual payer debit above expected: extra text") == PREFIX
    assert bank_failure_action("untrusted provider text") == PREFIX


def test_observer_vm_error_mapping_keeps_only_structured_reasons() -> None:
    message = "Virtual swap simulation rejected"
    base = f"{PREFIX}:vm_rejected"
    assert bank_failure_action(message) == base
    assert bank_failure_action(message, TransactionErrorFieldless.BlockhashNotFound) == (
        f"{base}:BlockhashNotFound"
    )
    custom = TransactionErrorInstructionError(3, InstructionErrorCustom(42))
    assert bank_failure_action(message, custom) == f"{base}:instruction_3:custom_42"
    fieldless = TransactionErrorInstructionError(3, InstructionErrorFieldless.InvalidArgument)
    assert bank_failure_action(message, fieldless) == f"{base}:instruction_3:InvalidArgument"
