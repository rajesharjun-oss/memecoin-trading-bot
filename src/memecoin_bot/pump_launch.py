"""Read-only proof of an exact Pump creation in a transaction already fetched by discovery."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from solders.pubkey import Pubkey
from solders.signature import Signature

from .constants import PUMP_PROGRAM_ID, TOKEN_2022_PROGRAM_ID, TOKEN_PROGRAM_ID

# pump-fun/pump-public-docs, idl/pump.json: create and create_v2.
_LAYOUT = {
    bytes((24, 30, 200, 40, 5, 28, 7, 119)): ("create", 9, TOKEN_PROGRAM_ID),
    bytes((214, 144, 76, 236, 95, 139, 49, 180)): ("create_v2", 7, TOKEN_2022_PROGRAM_ID),
}
_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_PROGRAM = Pubkey.from_string(PUMP_PROGRAM_ID)
PUMP_MINT_AUTHORITY = str(Pubkey.find_program_address([b"mint-authority"], _PROGRAM)[0])
PYTH_MINT = "HZ1JovNiVvGrGNiiYvEozEVgZ58xaU3RKwX8eACQBCt3"


@dataclass(frozen=True)
class Launch:
    mint: str
    curve: str
    signature: str
    slot: int
    block_time: int
    instruction: str


def _tag(data: object) -> bytes:
    if not isinstance(data, str) or not 10 <= len(data) <= 1700:
        return b""
    number = 0
    for ch in data:
        digit = _ALPHABET.find(ch)
        if digit < 0:
            return b""
        number = number * 58 + digit
    decoded = b"\0" * (len(data) - len(data.lstrip("1"))) + number.to_bytes(
        (number.bit_length() + 7) // 8, "big"
    )
    return decoded[:8]


def verified_launches(tx: dict[str, Any], signature: str, now: int) -> list[Launch]:
    meta = tx.get("meta")
    body = tx.get("transaction")
    slot = tx.get("slot")
    block_time = tx.get("blockTime")
    if (
        not isinstance(meta, dict)
        or meta.get("err", True) is not None
        or not isinstance(body, dict)
        or not isinstance(body.get("signatures"), list)
        or body["signatures"][:1] != [signature]
        or type(slot) is not int
        or slot <= 0
        or type(block_time) is not int
        or not now - 86400 <= block_time <= now + 30
    ):
        return []
    message = body.get("message")
    if not isinstance(message, dict):
        return []
    instructions = message.get("instructions")
    groups = meta.get("innerInstructions")
    if not isinstance(instructions, list) or not isinstance(groups, list):
        return []
    try:
        Signature.from_string(signature)
    except ValueError:
        return []
    launches = []
    for i, ix in enumerate(instructions):
        if not isinstance(ix, dict) or ix.get("programId") != PUMP_PROGRAM_ID:
            continue
        layout = _LAYOUT.get(_tag(ix.get("data")))
        accounts = ix.get("accounts")
        if not layout or not isinstance(accounts, list):
            continue
        kind, token_index, program = layout
        if (
            len(accounts) <= token_index
            or accounts[1] != PUMP_MINT_AUTHORITY
            or accounts[token_index] != program
        ):
            continue
        mint = accounts[0]
        if not isinstance(mint, str) or mint == PYTH_MINT:
            continue
        try:
            key = Pubkey.from_string(mint)
        except ValueError:
            continue
        curve = str(Pubkey.find_program_address([b"bonding-curve", bytes(key)], _PROGRAM)[0])
        if curve != accounts[2]:
            continue
        # A matching Token Program initialization must belong to this outer instruction.
        if any(
            _initializes(child, mint, program)
            for group in groups
            if isinstance(group, dict)
            and group.get("index") == i
            and isinstance(group.get("instructions"), list)
            for child in group["instructions"]
        ):
            launches.append(Launch(mint, curve, signature, slot, block_time, kind))
    return launches


def _initializes(child: object, mint: str, program: str) -> bool:
    if not isinstance(child, dict) or child.get("programId") != program:
        return False
    parsed = child.get("parsed")
    if not isinstance(parsed, dict) or parsed.get("type") not in (
        "initializeMint",
        "initializeMint2",
    ):
        return False
    info = parsed.get("info")
    return (
        isinstance(info, dict)
        and info.get("mint") == mint
        and info.get("mintAuthority") == PUMP_MINT_AUTHORITY
    )
