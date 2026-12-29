from __future__ import annotations

import sqlite3
import time
from itertools import count
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from solders.pubkey import Pubkey
from solders.signature import Signature

from memecoin_bot import pump_watch as watch
from memecoin_bot.constants import PUMP_PROGRAM_ID, TOKEN_2022_PROGRAM_ID, TOKEN_PROGRAM_ID
from memecoin_bot.discovery import discover_recent_mints
from memecoin_bot.memecoin_universe import classified_mints
from memecoin_bot.ohlcv import GeckoTerminalOhlcvClient, OhlcvError, PoolCandle
from memecoin_bot.pump_launch import PUMP_MINT_AUTHORITY, PYTH_MINT, verified_launches
from memecoin_bot.rpc import RpcClient

NOW = 1_800_000_030
MINT = str(Pubkey.new_unique())
CURVE = str(
    Pubkey.find_program_address(
        [b"bonding-curve", bytes(Pubkey.from_string(MINT))], Pubkey.from_string(PUMP_PROGRAM_ID)
    )[0]
)
SIG = str(Signature.new_unique())


def b58(b: bytes) -> str:
    n = int.from_bytes(b, "big")
    chars = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    digits = ""
    while n:
        n, i = divmod(n, 58)
        digits = chars[i] + digits
    return digits


def launch(v2: bool = True) -> dict[str, Any]:
    token = TOKEN_2022_PROGRAM_ID if v2 else TOKEN_PROGRAM_ID
    tag = bytes([214, 144, 76, 236, 95, 139, 49, 180] if v2 else [24, 30, 200, 40, 5, 28, 7, 119])
    accounts = [MINT, PUMP_MINT_AUTHORITY, CURVE] + ["unused"] * 13
    accounts[7 if v2 else 9] = token
    ins = {"programId": PUMP_PROGRAM_ID, "accounts": accounts, "data": b58(tag + b"test")}
    init = {
        "programId": token,
        "parsed": {
            "type": "initializeMint2",
            "info": {"mint": MINT, "mintAuthority": PUMP_MINT_AUTHORITY},
        },
    }
    return {
        "slot": 100,
        "blockTime": NOW - 60,
        "transaction": {"signatures": [SIG], "message": {"instructions": [ins]}},
        "meta": {
            "err": None,
            "innerInstructions": [{"index": 0, "instructions": [init]}],
            "postTokenBalances": [{"mint": PYTH_MINT}, {"mint": MINT}],
        },
    }


@pytest.fixture
def active(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("TRADE_STATE_PATH", str(tmp_path / "trade.sqlite3"))
    monkeypatch.setenv("LIVE_TRADING_ENABLED", "false")
    monkeypatch.setenv("PUMP_LAUNCH_WATCH_ENABLED", "true")
    monkeypatch.setattr(watch, "_PUMP_SCANS", count())
    monkeypatch.setattr(time, "time", lambda: NOW)
    return tmp_path


@pytest.mark.parametrize("v2", [False, True])
def test_creation_evidence(v2: bool) -> None:
    proof = verified_launches(launch(v2), SIG, NOW)
    assert [(p.mint, p.curve, p.signature) for p in proof] == [(MINT, CURVE, SIG)]


@pytest.mark.parametrize(
    "bad",
    [
        "failed",
        "missing_err",
        "program",
        "init",
        "mint",
        "curve",
        "authority",
        "signature",
        "unrelated",
        "swap",
        "late",
        "pyth",
    ],
)
def test_untrusted_or_unrelated_evidence_rejected(bad: str) -> None:
    t = launch()
    ix = t["transaction"]["message"]["instructions"][0]
    group = t["meta"]["innerInstructions"][0]
    if bad == "failed":
        t["meta"]["err"] = {"InstructionError": [0, 1]}
    elif bad == "missing_err":
        del t["meta"]["err"]
    elif bad == "program":
        ix["programId"] = str(Pubkey.new_unique())
    elif bad == "init":
        group["instructions"] = []
    elif bad == "mint":
        group["instructions"][0]["parsed"]["info"]["mint"] = PYTH_MINT
    elif bad == "curve":
        ix["accounts"][2] = MINT
    elif bad == "authority":
        ix["accounts"][1] = MINT
    elif bad == "signature":
        t["transaction"]["signatures"] = [str(Signature.new_unique())]
    elif bad == "unrelated":
        group["index"] = 1
    elif bad == "swap":
        ix["data"] = b58(b"not-create!")
    elif bad == "late":
        t["blockTime"] = NOW - 100_000
    elif bad == "pyth":
        ix["accounts"][0] = PYTH_MINT
    assert not verified_launches(t, SIG, NOW)


def test_scheduled_discovery_is_budget_neutral_and_never_an_entry(active: Path) -> None:
    calls = []

    class Rpc:
        def call(self, method: str, params: list[Any], **kwargs: object) -> Any:
            calls.append((method, params))
            return [{"signature": SIG}] if method == "getSignaturesForAddress" else launch()

    mints = discover_recent_mints(cast(RpcClient, Rpc()), [PUMP_PROGRAM_ID])
    assert not mints
    assert [c[0] for c in calls] == ["getSignaturesForAddress", "getTransaction"]
    assert calls[0][1][0] == PUMP_MINT_AUTHORITY
    assert watch.report()["verified_launches"] == 1
    assert not (active / "trade.sqlite3").exists()
    assert PYTH_MINT not in classified_mints() and MINT not in classified_mints()


def test_reservation_preserves_budget_and_classified_or_protected_slots(active: Path) -> None:
    watch.observe_transaction(launch(), SIG)
    approved = next(iter(classified_mints()))
    plan = [(approved, ("1m",)), ("held", ("1m",)), ("cached", ("1m",)), ("research", ("5m", "1h"))]
    assert watch.reserve_slot(plan, 5, {"held"}, {"cached"}, NOW) is None
    assert watch.reserve_slot(plan, 4, set(), set(), NOW) is None
    passive = [*plan, ("passive", ("1m",))]
    slot = watch.reserve_slot(passive, 6, {"held"}, {"cached"}, NOW)
    assert slot == watch.WatchSlot(4, MINT, CURVE)
    assert watch.reserve_slot([], 1, set(), set(), NOW + 60) is None
    assert watch.reserve_slot([], 1, set(), set(), NOW + 121) == watch.WatchSlot(0, MINT, CURVE)
    assert watch.reserve_slot([(MINT, ("1m",))], 2, set(), set(), NOW + 250) is None


def test_retains_only_matching_closed_observations_and_first_values(active: Path) -> None:
    watch.observe_transaction(launch(), SIG)
    watch.observe_transaction(launch(), SIG)
    stamp = NOW // 60 * 60 - 60

    def bar(m: str, p: str, t: int, c: str = "2") -> PoolCandle:
        return PoolCandle(m, p, "1m", t, "2", "3", "1", c, "8")

    watch.capture(
        MINT,
        CURVE,
        [
            bar(MINT, CURVE, stamp),
            bar(MINT, CURVE, stamp + 60),
            bar(MINT, CURVE, stamp - 60),
            bar(PYTH_MINT, CURVE, stamp),
            bar(MINT, "other", stamp),
        ],
        NOW,
    )
    watch.capture(MINT, CURVE, [bar(MINT, CURVE, stamp, "2.1")], NOW + 1)
    assert watch.report()["candles"] == 1
    with sqlite3.connect(active / watch.DB_NAME) as db:
        assert db.execute("SELECT c,observed,revised FROM bars").fetchone() == ("2", NOW, 1)
    assert not (active / "trade.sqlite3").exists()


@pytest.mark.parametrize("flag,live", [("false", "false"), ("true", "true")])
def test_disabled_or_live_no_watch(
    active: Path, monkeypatch: pytest.MonkeyPatch, flag: str, live: str
) -> None:
    monkeypatch.setenv("LIVE_TRADING_ENABLED", live)
    monkeypatch.setenv("PUMP_LAUNCH_WATCH_ENABLED", flag)
    assert watch.signature_address(PUMP_PROGRAM_ID) == PUMP_PROGRAM_ID
    watch.observe_transaction(launch(), SIG)
    assert watch.report()["verified_launches"] == 0 and not (active / watch.DB_NAME).exists()


def test_watch_fetch_never_retries() -> None:
    attempts = []

    def bad(req: httpx.Request) -> httpx.Response:
        attempts.append(req)
        return httpx.Response(503)

    with (
        httpx.Client(base_url="https://example.test", transport=httpx.MockTransport(bad)) as http,
        pytest.raises(OhlcvError),
    ):
        GeckoTerminalOhlcvClient(client=http).candles(MINT, CURVE, "1m", max_attempts=1)
    assert len(attempts) == 1
