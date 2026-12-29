"""Isolated matched paper run following the active worker's timestamped decisions."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import time
import uuid
from contextlib import ExitStack
from dataclasses import fields, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from solders.keypair import Keypair

from .automation import run_paper_exit_cycle
from .config import Settings
from .constants import LIVE_EXECUTION_LOCKED, MARKET_POLICY_VERSION
from .execution import (
    PaperExecutionError,
    paper_execution_failure_reason,
    paper_swap_input_lamports,
)
from .forward_performance import has_signal_evidence
from .journal import TradeJournal
from .models import OriginEvidence
from .operations import paper_exit_monitor_issues, paper_watchdog_issues
from .paper import PaperTradingService, _decision_is_recent
from .paper_comparison import _confirmed_15m
from .service import TradingService
from .strategy import StrategyDecision, attempt_paper_entry
from .virtual_bank import VirtualBankError, VirtualJupiter, VirtualRpc
from .worker_lock import exclusive_worker_lock


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _freeze(settings: Settings) -> str:
    values = {
        f.name: getattr(settings, f.name)
        for f in fields(settings)
        if f.name.startswith(("strategy_", "paper_", "forensics_", "max_"))
        or f.name in {"allow_token_2022", "token_forensics_enabled"}
    }
    h = hashlib.sha256(json.dumps(values, sort_keys=True, default=str).encode())
    for module in (
        "strategy",
        "strategy_lab",
        "execution",
        "exit_policy",
        "paper",
        "paper_comparison",
        "virtual_bank",
        "virtual_run",
        "transaction",
        "automation",
    ):
        spec = importlib.util.find_spec(f"memecoin_bot.{module}")
        if spec is None or spec.origin is None:
            raise ValueError("Frozen implementation could not be identified")
        h.update(Path(spec.origin).read_bytes().replace(b"\r\n", b"\n"))
    return h.hexdigest()


class RunJournal(TradeJournal):
    def __init__(self, path: Path, source: TradeJournal, rpc: VirtualRpc) -> None:
        if path.resolve().parent == source.path.parent or (
            path.exists() and path.samefile(source.path)
        ):
            raise ValueError("The run needs an independent state directory")
        if path.exists():
            with TradeJournal(path, readonly=True) as existing:
                if not existing.runtime_state("virtual_run"):
                    raise ValueError("Existing journal belongs to another run")
        super().__init__(path)
        self.source, self.rpc = source, rpc
        self.seq: int | None = None
        self._connection.execute("""CREATE TABLE IF NOT EXISTS virtual_opportunity (
            seq INTEGER PRIMARY KEY, decided_at TEXT NOT NULL, cycle TEXT NOT NULL,
            mint TEXT NOT NULL, verdict TEXT NOT NULL, alt INTEGER NOT NULL, action TEXT NOT NULL,
            position_id TEXT, alt_at_fill INTEGER)""")
        self._connection.execute(
            "CREATE INDEX IF NOT EXISTS virtual_cycle ON virtual_opportunity(cycle, action)"
        )

    def discovery_candidates(self, *, limit: int = 50) -> list[dict[str, object]]:
        return self.source.discovery_candidates(limit=limit)

    def discovery_candidate(self, mint: str) -> dict[str, object] | None:
        return self.source.discovery_candidate(mint)

    def market_snapshots(self, mint: str, *, limit: int = 10_000) -> list[dict[str, object]]:
        return self.source.market_snapshots(mint, limit=limit)

    def pool_candles(
        self, mint: str, pool: str, timeframe: str, *, limit: int = 10_000
    ) -> list[dict[str, object]]:
        return self.source.pool_candles(mint, pool, timeframe, limit=limit)

    def origin_trace_cache(self, mint: str) -> tuple[int, OriginEvidence | None] | None:
        return super().origin_trace_cache(mint) or self.source.origin_trace_cache(mint)

    def runtime_state(self, state_key: str) -> dict[str, object] | None:
        if state_key == "paper_watchdog":
            return self.source.runtime_state(state_key)
        return super().runtime_state(state_key)

    def open_paper_position(self, **kwargs: Any) -> dict[str, object]:
        execution = kwargs["execution"]
        proof = dict(self.rpc.proof)
        if (
            proof.get("passes") != 2
            or proof.get("mint") != kwargs["mint"]
            or proof.get("token_out_atomic", 0) < kwargs["token_amount"]
            or proof.get("input_lamports") != execution.get("quote_in_amount")
            or (
                proof.get("bank_rent_lamports") != execution.get("ata_rent_lamports")
                and not self.paper_mint_has_position(kwargs["mint"])
            )
            or kwargs["entry_lamports"]
            != proof["input_lamports"] + execution["explicit_cost_lamports"]
        ):
            raise VirtualBankError("Costed entry does not reconcile with the virtual bank")
        execution["virtual_bank"] = proof
        original_guard = kwargs["entry_guard"]

        def guard() -> None:
            original_guard()
            if self.seq is not None:
                final = _confirmed_15m(execution["entry_revalidation"], datetime.now(UTC))
                updated = self._connection.execute(
                    "UPDATE virtual_opportunity SET action='opened', position_id=?, alt_at_fill=? "
                    "WHERE seq=? AND action='pending'",
                    (kwargs["position_id"], int(final), self.seq),
                )
                if updated.rowcount != 1:
                    raise VirtualBankError("Opportunity already processed")

        kwargs["entry_guard"] = guard
        return super().open_paper_position(**kwargs)

    def batch(self, settings: Settings, paper: PaperTradingService) -> None:
        cursor = self.runtime_state("virtual_cursor")
        if cursor is None:
            raise ValueError("Virtual run cursor is missing")
        last = int(str(cursor["rowid"]))
        if last:
            anchor = self.source._connection.execute(
                "SELECT decision_id FROM strategy_decisions WHERE rowid=?", (last,)
            ).fetchone()
            if not anchor or anchor[0] != cursor["id"]:
                raise ValueError("Source paper journal changed during the run")
        rows = self.source._connection.execute(
            """
            SELECT rowid,created_at,mint,verdict,score,action,
            json_extract(evidence_json,'$.decision_cycle_id'),
            json_extract(evidence_json,'$.market_policy_version'),
            CASE WHEN verdict='eligible' THEN reasons_json END,
            CASE WHEN verdict='eligible' THEN evidence_json END, decision_id
            FROM strategy_decisions WHERE rowid>? ORDER BY rowid LIMIT 400""",
            (last,),
        ).fetchall()
        for seq, at, mint, verdict, score, action, cycle, version, reasons, raw, _ in rows:
            if not cycle or version != MARKET_POLICY_VERSION:
                continue
            ev = json.loads(raw) if raw else {}
            initial = verdict == "eligible" and has_signal_evidence(ev)
            alt = initial and _confirmed_15m(ev, datetime.fromisoformat(at))
            outcome = verdict if verdict != "eligible" else "pending"
            inserted = self._connection.execute(
                "INSERT OR IGNORE INTO virtual_opportunity "
                "(seq,decided_at,cycle,mint,verdict,alt,action) VALUES (?,?,?,?,?,?,?)",
                (seq, at, cycle, mint, verdict, int(alt), outcome),
            )
            if not inserted.rowcount or outcome != "pending":
                continue
            if not initial or not _decision_is_recent(ev):
                outcome = "stale_or_incomplete"
            elif ev.get("decision_cycle_breakers") or action.startswith("circuit_breaker:"):
                outcome = "source_breaker"
            elif self._connection.execute(
                "SELECT 1 FROM virtual_opportunity WHERE cycle=? AND action='opened' LIMIT 1",
                (cycle,),
            ).fetchone():
                outcome = "cycle_already_filled"
            else:
                decision = StrategyDecision(
                    mint,
                    score,
                    "eligible",
                    tuple(json.loads(reasons)),
                    {**ev, "source_seq": seq, "source_saved_at": at},
                )
                self.seq = seq
                self.rpc.cash = self.paper_cash_lamports(settings.paper_starting_lamports)
                try:
                    outcome, opened = attempt_paper_entry(
                        settings=settings, paper=paper, journal=self, decision=decision
                    )
                    if opened is not None:
                        continue
                finally:
                    self.seq = None
            self._connection.execute(
                "UPDATE virtual_opportunity SET action=? WHERE seq=?", (outcome, seq)
            )
        if rows:
            self.set_runtime_state("virtual_cursor", {"rowid": rows[-1][0], "id": rows[-1][-1]})


def run_status(journal: TradeJournal) -> dict[str, Any]:
    counts = journal._connection.execute("""SELECT COUNT(*), COUNT(DISTINCT mint),
        COALESCE(SUM(verdict='eligible'),0), COALESCE(SUM(alt),0), COALESCE(SUM(action='opened'),0),
        COALESCE(SUM(action='opened' AND alt AND alt_at_fill),0)
        FROM virtual_opportunity""").fetchone()
    result = dict(
        zip(
            (
                "decisions",
                "mints",
                "baseline_eligible",
                "alternative_eligible",
                "baseline_fills",
                "alternative_fills",
            ),
            counts,
            strict=True,
        )
    )
    first = journal._connection.execute(
        "SELECT position_id FROM virtual_opportunity WHERE action='opened' ORDER BY seq LIMIT 1"
    ).fetchone()
    # Closed-position net cash uses settled sale proceeds, including partial exits.
    # A missing close stays undefined. Unmarked open positions never enter this measure.
    closed = journal._connection.execute("""
        SELECT COUNT(*), SUM(p.realized_lamports - p.entry_lamports),
        COALESCE(SUM(o.alt AND o.alt_at_fill),0),
        SUM(CASE WHEN o.alt AND o.alt_at_fill THEN p.realized_lamports - p.entry_lamports END)
        FROM virtual_opportunity o JOIN paper_positions p ON p.position_id=o.position_id
        WHERE o.action='opened' AND p.status='closed'""").fetchone()
    return {
        **result,
        "closed_positions": {"current": closed[0], "with_15m": closed[2]},
        "closed_net_lamports": {"current": closed[1], "with_15m": closed[3]},
        "run": journal.runtime_state("virtual_run"),
        "campaign": journal.runtime_state("paper_campaign"),
        "exit_monitor": (journal.runtime_state("paper_exit_monitor") or {}).get(
            "last_completed_at"
        ),
        "first_fill": verify_fill(journal, first[0]) if first else None,
    }


def verify_fill(journal: TradeJournal, pid: str) -> dict[str, Any]:
    pos = journal.paper_position(pid)
    execution = pos["entry_execution"]
    if not isinstance(execution, dict):
        raise VirtualBankError("Missing fill evidence")
    proof = execution["virtual_bank"]
    buy = journal._connection.execute(
        "SELECT input_amount,output_amount,created_at FROM paper_fills "
        "WHERE position_id=? AND side='buy'",
        (pid,),
    ).fetchall()
    if (
        len(buy) != 1
        or buy[0][0] != pos["entry_lamports"]
        or buy[0][1] != pos["token_amount"]
        or (
            proof["passes"] != 2
            or proof["mint"] != pos["mint"]
            or buy[0][1] > proof["token_out_atomic"]
            or buy[0][0] != proof["input_lamports"] + execution["explicit_cost_lamports"]
            or proof["virtual_payer_before"] - proof["virtual_payer_after"]
            != proof["input_lamports"] + proof["bank_fee_lamports"] + proof["bank_rent_lamports"]
        )
    ):
        raise VirtualBankError("Persisted fill reconciliation failed")
    return {
        "verified": True,
        "mint": pos["mint"],
        "filled_at": buy[0][2],
        "ledger_debit": buy[0][0],
        "ledger_tokens_atomic": buy[0][1],
        "modeled_costs_lamports": execution["explicit_cost_lamports"],
        "bank": proof,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["worker", "status", "commission"])
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    args = parser.parse_args()
    if args.mode == "status":
        with TradeJournal(args.state, readonly=True) as j:
            print(json.dumps(run_status(j)))
        return
    s = Settings.from_env(Path("/dev/null"))
    if not LIVE_EXECUTION_LOCKED or s.live_trading_enabled:
        raise ValueError("Locked paper mode is required")
    s = replace(s, state_path=args.state, keypair_path=None)
    run_id = str(uuid.uuid4())
    key = Keypair()
    kind = "commission" if args.mode == "commission" else "matched"
    with ExitStack() as stack:
        stack.enter_context(exclusive_worker_lock(args.state))
        source = stack.enter_context(TradeJournal(args.source, readonly=True))
        rpc = VirtualRpc(s.rpc_url, key.pubkey())
        stack.callback(rpc.close)
        router = stack.enter_context(VirtualJupiter(s.jupiter_api_key, rpc))
        journal = RunJournal(args.state, source, rpc)
        stack.callback(journal.close)
        trade = TradingService(settings=s, rpc=rpc, jupiter=router, keypair=key, journal=journal)
        paper = PaperTradingService(
            settings=s,
            trading=trade,
            jupiter=router,
            journal=journal,
            taker_pubkey=str(key.pubkey()),
        )
        manifest = journal.runtime_state("virtual_run")
        digest = _freeze(s)
        if manifest is None:
            manifest = {
                "started_at": _now(),
                "kind": kind,
                "freeze_sha256": digest,
                "starting_lamports": s.paper_starting_lamports,
            }
            latest = source._connection.execute(
                "SELECT rowid,decision_id FROM strategy_decisions ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            journal.set_runtime_state(
                "virtual_cursor",
                {"rowid": latest[0] if latest else 0, "id": latest[1] if latest else None},
            )
            journal.set_runtime_state(
                "paper_campaign",
                {
                    "mode": "forward_paper_only",
                    "status": "active",
                    "started_at": manifest["started_at"],
                },
            )
            journal.set_runtime_state("virtual_run", manifest)
        if manifest.get("kind") != kind or manifest.get("freeze_sha256") != digest:
            raise ValueError("Run settings or code differ from the frozen manifest")
        journal._connection.execute(
            "UPDATE virtual_opportunity SET action='interrupted_attempt' WHERE action='pending'"
        )
        if kind == "commission":
            commission(s, journal, paper)
            return
        previous = journal.runtime_state("paper_exit_monitor") or {}
        if any(
            p["status"] == "open" for p in journal.paper_positions()
        ) and paper_exit_monitor_issues(previous, s.paper_exit_interval_seconds):
            journal.set_runtime_state(
                "paper_campaign",
                {
                    "mode": "forward_paper_only",
                    "status": "interrupted",
                    "started_at": manifest["started_at"],
                },
            )
        if (journal.runtime_state("paper_campaign") or {}).get("status") == "interrupted":
            raise ValueError("Virtual campaign has an interrupted open position")
        next_exit = 0.0
        while True:
            if time.monotonic() >= next_exit:
                result = run_paper_exit_cycle(settings=s, paper=paper, journal=journal)
                journal.set_runtime_state(
                    "paper_exit_monitor",
                    {
                        "state": "running",
                        "run_id": run_id,
                        "last_completed_run_id": run_id,
                        "last_completed_at": _now(),
                        "last_error": "evaluation_failed" if result["evaluation_failed"] else None,
                        "last_result": {k: result[k] for k in ("exit_failures", "quote_failures")},
                    },
                )
                next_exit = time.monotonic() + s.paper_exit_interval_seconds
            journal.batch(s, paper)
            time.sleep(2)


def commission(s: Settings, journal: RunJournal, paper: PaperTradingService) -> None:
    """Exercise the normal manual paper API in its own ledger; never enters strategy statistics."""
    existing = journal.paper_fills(limit=1)
    if existing:
        print(json.dumps(verify_fill(journal, str(existing[0]["position_id"]))))
        return
    # The normal entry guard also checks watchdog and exit health for a forward campaign.
    marker = str(uuid.uuid4())
    result = run_paper_exit_cycle(settings=s, paper=paper, journal=journal)
    journal.set_runtime_state(
        "paper_exit_monitor",
        {
            "state": "running",
            "run_id": marker,
            "last_completed_run_id": marker,
            "last_completed_at": _now(),
            "last_result": {k: result[k] for k in ("exit_failures", "quote_failures")},
        },
    )
    if paper_watchdog_issues(journal.runtime_state("paper_watchdog") or {}):
        raise ValueError("Source watchdog unavailable")
    errors: list[str] = []
    candidates = journal.discovery_candidates(limit=100)
    for candidate in candidates:
        mint = str(candidate["mint"])
        liquidity = paper._liquidity_usd(mint)
        if (
            liquidity is None
            or liquidity < s.strategy_min_liquidity_usd
            or candidate.get("audit_status") != "safe"
        ):
            continue
        journal.rpc.cash = journal.paper_cash_lamports(s.paper_starting_lamports)
        try:
            opened = paper.open(
                mint=mint, lamports=paper_swap_input_lamports(s, journal.rpc.cash), slippage_bps=100
            )
            print(json.dumps(verify_fill(journal, opened["position"]["position_id"])))
            return
        except Exception as exc:
            reason = type(exc).__name__
            if isinstance(exc, VirtualBankError):
                reason = str(exc)
            elif isinstance(exc, PaperExecutionError):
                reason = paper_execution_failure_reason(exc)
            errors.append(reason)
            if len(errors) >= 3:
                break
    print(json.dumps({"verified": False, "attempt_errors": errors}))


if __name__ == "__main__":
    main()
