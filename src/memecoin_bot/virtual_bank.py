"""Read-only mainnet inputs and a private, virtually funded Solana bank for paper buys."""

from __future__ import annotations

import base64
from collections import OrderedDict
from datetime import UTC, datetime
from typing import Any

from solders.account import Account
from solders.clock import Clock
from solders.litesvm import LiteSVM
from solders.pubkey import Pubkey
from solders.sysvar import CLOCK
from solders.transaction import VersionedTransaction
from solders.transaction_metadata import FailedTransactionMetadata

from .constants import LIVE_EXECUTION_LOCKED, TOKEN_2022_PROGRAM_ID, TOKEN_PROGRAM_ID, WSOL_MINT
from .forensics import derive_associated_token_account
from .jupiter import JupiterClient
from .models import RouteQuote
from .rpc import RpcClient
from .transaction import _blockhash

LOADER = "BPFLoaderUpgradeab1e11111111111111111111111"
READ_METHODS = frozenset(
    {
        "getAccountInfo",
        "getMultipleAccounts",
        "getSlot",
        "getSignaturesForAddress",
        "getTransaction",
        "getTokenLargestAccounts",
        "isBlockhashValid",
    }
)


class VirtualBankError(RuntimeError):
    """A missing or inconsistent simulation input must leave the paper entry unfilled."""


def _need(ok: object, message: str) -> None:
    if not ok:
        raise VirtualBankError(message)


def _require_router_blockhash(result: object) -> None:
    if not isinstance(result, dict):
        raise VirtualBankError("Malformed blockhash validity response")
    _need("value" in result, "Missing blockhash validity value")
    valid = result["value"]
    _need(valid is not False, "Router blockhash rejected at processed commitment")
    _need(valid is True, "Malformed blockhash validity response")


def _require_reconciled_output(
    *,
    tokens: int,
    payer_before: int,
    payer_after: int,
    input_lamports: int,
    fee_lamports: int,
    rent_lamports: int,
) -> None:
    debit = payer_before - payer_after
    expected = input_lamports + fee_lamports + rent_lamports
    if debit == expected:
        _need(tokens > 0, "Virtual token output is zero")
        return
    if tokens > 0:
        raise VirtualBankError(
            "Virtual payer debit above expected"
            if debit > expected
            else "Virtual payer debit below expected"
        )
    raise VirtualBankError(
        "Zero token output and virtual payer debit above expected"
        if debit > expected
        else "Zero token output and virtual payer debit below expected"
    )


def _raw(account: dict[str, Any]) -> bytes:
    encoded = account["data"]
    _need(
        isinstance(encoded, list) and len(encoded) == 2 and encoded[1] == "base64",
        "Unexpected account encoding",
    )
    return base64.b64decode(encoded[0], validate=True)


class VirtualRpc(RpcClient):
    def __init__(self, url: str, payer: Pubkey) -> None:
        super().__init__(url)
        self.payer = payer
        self.cash = 0
        self.bank: LiteSVM | None = None
        self.ata = ""
        self.mint = ""
        self.token_program = ""
        self.input_amount = 0
        self.proof: dict[str, Any] = {}
        self._programs: OrderedDict[tuple[str, bytes, int], bytes] = OrderedDict()

    def prepare(self, build: dict[str, Any], mint: str, amount: int) -> None:
        self.bank = None
        self.proof = {}
        _need(LIVE_EXECUTION_LOCKED and self.cash > amount > 0, "Virtual payer cash is unavailable")
        blockhash, _ = _blockhash(build.get("blockhashWithMetadata"))
        valid = self.call("isBlockhashValid", [str(blockhash), {"commitment": "processed"}])
        _require_router_blockhash(valid)
        keys = {str(CLOCK), mint, str(self.payer)}
        instructions = [*(build.get("setupInstructions") or []), build["swapInstruction"]]
        if build.get("cleanupInstruction"):
            instructions.append(build["cleanupInstruction"])
        for instruction in instructions:
            keys.add(instruction["programId"])
            keys.update(meta["pubkey"] for meta in instruction["accounts"])
        lookups = build.get("addressesByLookupTableAddress")
        if not isinstance(lookups, dict):
            raise VirtualBankError("Lookup table metadata is unavailable")
        keys.update(lookups)
        slots: list[int] = []

        def accounts(
            addresses: list[str], section: tuple[int, int] | None = None
        ) -> dict[str, Any]:
            _need(0 < len(addresses) <= 100 and len(slots) < 24, "Route snapshot exceeds budget")
            config: dict[str, Any] = {"encoding": "base64", "commitment": "confirmed"}
            if slots:
                config["minContextSlot"] = slots[0]
            if section is not None:
                config["dataSlice"] = dict(zip(("offset", "length"), section, strict=True))
            result = self.call("getMultipleAccounts", [addresses, config], attempts=1)
            slot = result["context"]["slot"]
            _need(
                type(slot) is int and (not slots or 0 <= slot - slots[0] <= 12),
                "Route snapshot slot spread exceeded",
            )
            slots.append(slot)
            return {
                key: value
                for key, value in zip(addresses, result["value"], strict=True)
                if value is not None
            }

        state = accounts(sorted(keys))
        _need(str(self.payer) not in state, "Virtual identity exists on the public network")
        owner = state[mint]["owner"]
        _need(owner in {TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID}, "Unknown mint owner")
        ata = derive_associated_token_account(str(self.payer), mint, owner)
        _need(ata in keys and ata not in state, "Unexpected virtual output account")
        programs: dict[str, str] = {}
        for k, value in state.items():
            if value["executable"] and value["owner"] == LOADER:
                data = _raw(value)
                _need(len(data) == 36 and data[:4] == b"\x02\0\0\0", "Invalid program pointer")
                programs[k] = str(Pubkey.from_bytes(data[4:]))
        addresses = sorted(set(programs.values()))
        headers = accounts(addresses, (0, 45)) if addresses else {}
        bank = LiteSVM().with_mainnet_features()
        bank.warp_to_slot(slots[0])
        bank.set_clock(Clock.from_bytes(_raw(state[str(CLOCK)])))
        for address, row in state.items():
            if address.startswith("Sysvar") or row["executable"]:
                continue
            bank.set_account(
                Pubkey.from_string(address),
                Account(
                    row["lamports"],
                    _raw(row),
                    Pubkey.from_string(row["owner"]),
                    False,
                    row["rentEpoch"],
                ),
            )
        for address, pd in programs.items():
            header = headers[pd]
            head = _raw(header)
            size = header["space"]
            _need(
                header["owner"] == LOADER
                and len(head) == 45
                and head[:4] == b"\x03\0\0\0"
                and type(size) is int
                and 45 < size <= 16_000_000,
                "Invalid program metadata",
            )
            key = (pd, head, size)
            elf = self._programs.get(key)
            if elf is None:
                chunks = [
                    _raw(accounts([pd], (offset, min(1_400_000, size - offset)))[pd])
                    for offset in range(0, size, 1_400_000)
                ]
                data = b"".join(chunks)
                _need(
                    len(data) == size and data[:45] == head and data[45:49] == b"\x7fELF",
                    "Inconsistent program image",
                )
                elf = data[45:]
                self._programs[key] = elf
                while sum(map(len, self._programs.values())) > 32_000_000:
                    self._programs.popitem(last=False)
            bank.add_program_with_loader(
                Pubkey.from_string(address), elf, Pubkey.from_string(LOADER)
            )
        if addresses:
            final = accounts(addresses, (0, 45))
            _need(
                all(
                    _raw(final[p]) == _raw(headers[p]) and final[p]["space"] == headers[p]["space"]
                    for p in addresses
                ),
                "A program changed during the snapshot",
            )
        for address, row in state.items():
            if row["executable"] and row["owner"] in {
                "BPFLoader2111111111111111111111111111111111",
                "BPFLoader1111111111111111111111111111111111",
            }:
                bank.add_program_with_loader(
                    Pubkey.from_string(address), _raw(row), Pubkey.from_string(row["owner"])
                )
        bank.set_account(self.payer, Account(self.cash, b"", Pubkey.default()))
        build["blockhashWithMetadata"] = {
            **build["blockhashWithMetadata"],
            "blockhash": str(bank.latest_blockhash()),
        }
        self.bank, self.ata, self.mint, self.token_program, self.input_amount = (
            bank,
            ata,
            mint,
            owner,
            amount,
        )
        self.proof = {
            "backend": "virtual_sol_v1",
            "first_slot": slots[0],
            "last_slot": max(slots),
            "input_lamports": amount,
            "virtual_payer_before": self.cash,
            "passes": 0,
        }

    def call(self, method: str, params: list[Any], *, attempts: int = 3) -> Any:
        if method == "simulateTransaction":
            return self._simulate(params)
        if method == "getAccountInfo" and self.bank is not None and params[0] == self.ata:
            return {"value": None}
        _need(method in READ_METHODS, "RPC method forbidden in virtual paper mode")
        return super().call(method, params, attempts=attempts)

    def _simulate(self, params: list[Any]) -> dict[str, Any]:
        bank = self.bank
        if bank is None or params[1].get("sigVerify") is not True:
            raise VirtualBankError("Verified virtual bank required")
        tx = VersionedTransaction.from_bytes(base64.b64decode(params[0], validate=True))
        _need(
            tx.message.account_keys[0] == self.payer and all(tx.verify_with_results()),
            "Invalid virtual transaction identity",
        )
        result = bank.simulate_transaction(tx)
        if isinstance(result, FailedTransactionMetadata):
            raise VirtualBankError("Virtual swap simulation rejected")
        post = dict(result.post_accounts())
        output, payer = post.get(Pubkey.from_string(self.ata)), post.get(self.payer)
        _need(output is not None and payer is not None, "Virtual post-accounts are missing")
        assert output is not None and payer is not None
        data = bytes(output.data)
        _need(
            str(output.owner) == self.token_program
            and len(data) >= 165
            and data[:32] == bytes(Pubkey.from_string(self.mint))
            and data[32:64] == bytes(self.payer),
            "Virtual output token identity mismatch",
        )
        tokens = int.from_bytes(data[64:72], "little")
        fee = result.meta().fee()
        _require_reconciled_output(
            tokens=tokens,
            payer_before=self.cash,
            payer_after=payer.lamports,
            input_lamports=self.input_amount,
            fee_lamports=fee,
            rent_lamports=output.lamports,
        )
        units = result.meta().compute_units_consumed()
        self.proof.update(
            passes=self.proof["passes"] + 1,
            token_out_atomic=tokens,
            bank_fee_lamports=fee,
            bank_rent_lamports=output.lamports,
            virtual_payer_after=payer.lamports,
            units=units,
            mint=self.mint,
            simulated_at=datetime.now(UTC).isoformat(),
        )
        return {
            "value": {
                "err": None,
                "unitsConsumed": units,
                "accounts": [{"owner": self.token_program, "lamports": output.lamports}],
            }
        }


class VirtualJupiter(JupiterClient):
    def __init__(self, api_key: str | None, rpc: VirtualRpc) -> None:
        super().__init__(api_key)
        self.rpc = rpc

    def build(
        self,
        *,
        input_mint: str,
        output_mint: str,
        amount: int,
        taker: str,
        slippage_bps: int,
        quote: RouteQuote,
        max_priority_fee_lamports: int,
    ) -> dict[str, Any]:
        _need(
            input_mint == WSOL_MINT and quote.api_version == "v2" and taker == str(self.rpc.payer),
            "Virtual experiment requires a fee-free SOL input route",
        )
        build = super().build(
            input_mint=input_mint,
            output_mint=output_mint,
            amount=amount,
            taker=taker,
            slippage_bps=slippage_bps,
            quote=quote,
            max_priority_fee_lamports=max_priority_fee_lamports,
        )
        self.rpc.prepare(build, output_mint, amount)
        return build
