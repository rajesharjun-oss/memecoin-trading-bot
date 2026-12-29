"""Allowlisted diagnostics for paper-only bank rejections."""

from solders.transaction_status import (
    InstructionErrorCustom,
    InstructionErrorFieldless,
    TransactionErrorFieldless,
    TransactionErrorInstructionError,
    TransactionErrorType,
)

_VIRTUAL_GUARDS = {
    "Unexpected account encoding": "account_encoding",
    "Virtual payer cash is unavailable": "payer_cash",
    "Router blockhash is unavailable": "router_blockhash",
    "Router blockhash rejected at processed commitment": "router_blockhash_false",
    "Missing blockhash validity value": "router_blockhash_missing",
    "Malformed blockhash validity response": "router_blockhash_malformed",
    "Lookup table metadata is unavailable": "lookup_metadata",
    "Route snapshot exceeds budget": "snapshot_budget",
    "Route snapshot slot spread exceeded": "snapshot_slot_spread",
    "Virtual identity exists on the public network": "payer_already_exists",
    "Unknown mint owner": "mint_owner",
    "Unexpected virtual output account": "output_account",
    "Invalid program pointer": "program_pointer",
    "Invalid program metadata": "program_metadata",
    "Inconsistent program image": "program_image",
    "A program changed during the snapshot": "program_changed",
    "RPC method forbidden in virtual paper mode": "rpc_method",
    "Verified virtual bank required": "bank_required",
    "Invalid virtual transaction identity": "transaction_identity",
    "Virtual swap simulation rejected": "vm_rejected",
    "Virtual post-accounts are missing": "post_accounts",
    "Virtual output token identity mismatch": "output_identity",
    "Virtual payer debit does not reconcile": "payer_debit_mismatch",
    "Virtual token output is zero": "zero_token_output",
    "Virtual payer debit above expected": "payer_debit_above_expected",
    "Virtual payer debit below expected": "payer_debit_below_expected",
    "Zero token output and virtual payer debit above expected": (
        "zero_token_output_and_payer_debit_above_expected"
    ),
    "Zero token output and virtual payer debit below expected": (
        "zero_token_output_and_payer_debit_below_expected"
    ),
    "Virtual experiment requires a fee-free SOL input route": "input_route",
    "Total entry debit exceeds the experiment cap": "entry_debit_cap",
    "Paper trigger claim is missing": "trigger_claim",
    "Costed entry does not reconcile with the virtual bank": "entry_proof_mismatch",
    "Opportunity already processed": "opportunity_consumed",
    "Missing fill evidence": "fill_evidence_missing",
    "Persisted fill reconciliation failed": "fill_reconciliation",
}


def bank_failure_action(message: str, error: TransactionErrorType | None = None) -> str:
    base = "simulation_failed:VirtualBankError"
    code = _VIRTUAL_GUARDS.get(message)
    if code is None:
        return base
    if code == "vm_rejected":
        if isinstance(error, TransactionErrorInstructionError):
            code += f":instruction_{error.index}"
            if isinstance(error.err, InstructionErrorCustom):
                code += f":custom_{error.err.code}"
            elif isinstance(error.err, InstructionErrorFieldless):
                code += f":{str(error.err).rsplit('.', 1)[-1]}"
        elif isinstance(error, TransactionErrorFieldless):
            # A closed SDK enum. Other error variants can carry arbitrary program text.
            code += f":{str(error).rsplit('.', 1)[-1]}"
    return f"{base}:{code}"
