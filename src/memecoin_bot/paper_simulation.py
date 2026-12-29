"""Stable paper decision labels for the existing transaction validator."""

from __future__ import annotations

from .transaction import TransactionError

_RPC_ERRORS = {
    "'AccountNotFound'": "account_not_found",
    "'InsufficientFundsForFee'": "insufficient_fee_balance",
    "'InvalidAccountForFee'": "invalid_fee_payer",
    "'ProgramAccountNotFound'": "program_account_not_found",
    "'BlockhashNotFound'": "blockhash_not_found",
}
PAPER_SIMULATION_REASONS = frozenset(_RPC_ERRORS.values()) | {
    "instruction_error",
    "rpc_simulation_error",
}


def transaction_failure_action(error: TransactionError) -> str:
    """Only serialize allowlisted reasons. Provider text can contain arbitrary logs."""
    action = "simulation_failed:TransactionError"
    message = str(error)
    prefix = "Transaction simulation failed: "
    if not message.startswith(prefix):
        return action
    # The validator formats the RPC err separately, before its program-log tail.
    # An error mentioned only in the logs cannot identify the failing check.
    reason, delimiter, _ = message[len(prefix) :].partition("; logs=")
    if not delimiter:
        return action
    if reason.startswith("{'InstructionError': ["):
        code = "instruction_error"
    else:
        code = _RPC_ERRORS.get(reason, "rpc_simulation_error")
    return f"{action}:{code}"
