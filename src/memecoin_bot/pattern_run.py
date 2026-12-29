"""Independent, forward-only breakout and pullback paper portfolios."""

from __future__ import annotations

import argparse
import hashlib
import json
import time
import uuid
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from solders.keypair import Keypair

from . import pattern_signals
from .automation import run_paper_exit_cycle
from .config import Settings
from .constants import LIVE_EXECUTION_LOCKED, MARKET_POLICY_VERSION
from .execution import paper_swap_input_lamports
from .journal import TradeJournal
from .memecoin_universe import PAPER_UNIVERSE_ID, classified_mints
from .operations import paper_exit_monitor_issues
from .paper import (
    PaperTradingError,
    PaperTradingService,
    StalePaperDecisionError,
    _decision_is_recent,
)
from .pattern_signals import ENTRY_CAP, PATTERNS, STARTING_CASH, Pattern, assess
from .service import TradingService
from .strategy import StrategyDecision, attempt_paper_entry
from .virtual_bank import VirtualBankError, VirtualJupiter, VirtualRpc
from .virtual_run import RunJournal, _freeze, _now, verify_fill
from .worker_lock import WorkerAlreadyRunningError, exclusive_worker_lock

CARRIED_BREAKER = "consecutive_loss_limit_carried_forward"


class PatternPaper(PaperTradingService):
    name: Pattern
    entry_hold: str | None = None

    def open(self, **kwargs: Any) -> dict[str, Any]:
        if self.entry_hold and kwargs["mint"] in classified_mints():
            raise PaperTradingError(f"Paper entry paused: {self.entry_hold}")
        # The collector's pending restart must see both journals flat and keep
        # new entries out until its exit monitor has recovered. Exits never take this lock.
        try:
            with exclusive_worker_lock(self.settings.state_path.with_name("collector-cutover")):
                return super().open(**kwargs)
        except WorkerAlreadyRunningError as exc:
            raise PaperTradingError("Paper entry paused for collector maintenance") from exc

    def _confirm_entry(
        self, candidate: dict[str, object], decision: StrategyDecision
    ) -> StrategyDecision:
        checked = super()._confirm_entry(candidate, decision)
        _, trigger = assess(self.name, checked, self.settings, self.journal)
        if trigger is None:
            raise StalePaperDecisionError("Pattern expired before paper fill")
        return trigger


class PatternJournal(RunJournal):
    def prepare(self) -> None:
        self._connection.execute("""CREATE TABLE IF NOT EXISTS pattern_decisions (
            seq INTEGER PRIMARY KEY, cycle TEXT NOT NULL, mint TEXT NOT NULL,
            observed_at TEXT NOT NULL, result TEXT NOT NULL, signal TEXT NOT NULL,
            pool TEXT, breakout INTEGER, position_id TEXT)""")
        self._connection.execute("""CREATE UNIQUE INDEX IF NOT EXISTS consumed_pattern
            ON pattern_decisions(mint,pool,breakout) WHERE breakout IS NOT NULL""")
        self._connection.execute("""CREATE INDEX IF NOT EXISTS pattern_cycle
            ON pattern_decisions(cycle,result)""")

    def market_snapshots(self, mint: str, *, limit: int = 10_000) -> list[dict[str, object]]:
        return self.source.market_snapshots(mint, limit=min(limit, 300))

    def pool_candles(
        self, mint: str, pool: str, timeframe: str, *, limit: int = 10_000
    ) -> list[dict[str, object]]:
        return self.source.pool_candles(mint, pool, timeframe, limit=min(limit, 300))

    def open_paper_position(self, **kwargs: Any) -> dict[str, object]:
        if not 0 < kwargs["entry_lamports"] <= ENTRY_CAP:
            raise VirtualBankError("Total entry debit exceeds the experiment cap")
        decision = kwargs["decision"]
        initial = decision.evidence["candle_policy"]["entry_pattern"]
        original_guard = kwargs["entry_guard"]

        def guard() -> None:
            original_guard()
            final = kwargs["execution"]["entry_revalidation"]["candle_policy"]["entry_pattern"]
            if final != initial:
                raise StalePaperDecisionError("Trigger changed while requesting a paper quote")
            saved = self._connection.execute(
                "UPDATE pattern_decisions SET result='opened',position_id=? "
                "WHERE seq=? AND result='pending' AND mint=? AND pool=? AND breakout=?",
                (
                    kwargs["position_id"],
                    decision.evidence["source_seq"],
                    decision.mint,
                    initial["pool"],
                    initial["breakout"],
                ),
            )
            if saved.rowcount != 1:
                raise VirtualBankError("Paper trigger claim is missing")

        kwargs["entry_guard"] = guard
        return super().open_paper_position(**kwargs)

    def consume(
        self, name: Pattern, row: tuple[Any, ...], settings: Settings, paper: PatternPaper
    ) -> None:
        seq, timestamp, mint, cycle, score, raw = row
        if self._connection.execute(
            "SELECT 1 FROM pattern_decisions WHERE seq=?", (seq,)
        ).fetchone():
            return
        evidence = json.loads(raw)
        decision = StrategyDecision(mint, score, "observe", (), {**evidence, "source_seq": seq})
        signal, trigger = "market_gate", None
        if mint not in classified_mints():
            signal = "outside_memecoin_universe"
        elif evidence.get("market_gate_verdict") == "eligible":
            if not _decision_is_recent(evidence):
                signal = "stale_or_incomplete"
            else:
                signal, trigger = assess(name, decision, settings, self)
        claim = trigger.evidence["candle_policy"] if trigger is not None else {}
        assert isinstance(claim, dict)
        details = claim.get("entry_pattern", {})
        result = signal
        if trigger is not None:
            result = "pending"
            if paper.entry_hold:
                result = f"circuit_breaker:{paper.entry_hold}"
            elif evidence.get("decision_cycle_breakers") != []:
                result = "source_breaker"
            elif self._connection.execute(
                "SELECT 1 FROM pattern_decisions WHERE cycle=? AND result='opened' LIMIT 1",
                (cycle,),
            ).fetchone():
                result = "cycle_already_filled"
        claimed = self._connection.execute(
            "INSERT OR IGNORE INTO pattern_decisions VALUES (?,?,?,?,?,?,?,?,NULL)",
            (
                seq,
                cycle,
                mint,
                timestamp,
                result,
                signal,
                details.get("pool"),
                details.get("breakout") if result == "pending" else None,
            ),
        )
        if not claimed.rowcount:
            self._connection.execute(
                "INSERT OR IGNORE INTO pattern_decisions VALUES "
                "(?,?,?,?,'duplicate_signal',?,NULL,NULL,NULL)",
                (seq, cycle, mint, timestamp, signal),
            )
            return
        if result == "pending" and trigger is not None:
            self.rpc.cash = self.paper_cash_lamports(STARTING_CASH)
            outcome, opened = attempt_paper_entry(
                settings=settings, paper=paper, journal=self, decision=trigger
            )
            if opened is None:
                self._connection.execute(
                    "UPDATE pattern_decisions SET result=? WHERE seq=?", (outcome, seq)
                )


def report(journal: TradeJournal) -> dict[str, Any]:
    db = journal._connection
    counts = db.execute("""SELECT COUNT(*),COUNT(DISTINCT mint),
        COUNT(CASE WHEN signal='triggered' THEN 1 END),COUNT(position_id)
        FROM pattern_decisions""").fetchone()
    first = db.execute(
        "SELECT position_id FROM pattern_decisions WHERE position_id IS NOT NULL "
        "ORDER BY seq LIMIT 1"
    ).fetchone()
    closed, pnl = db.execute("""SELECT COUNT(*),SUM(realized_lamports-entry_lamports)
        FROM paper_positions WHERE status='closed'""").fetchone()
    open_count, open_cost, open_proceeds = db.execute("""SELECT COUNT(*),SUM(entry_lamports),
        SUM(realized_lamports) FROM paper_positions WHERE status='open'""").fetchone()
    return {
        "decisions": counts[0],
        "mints": counts[1],
        "signals": counts[2],
        "fills": counts[3],
        "closed": closed,
        "closed_net_lamports": pnl,
        "open": open_count,
        "open_entry_debits_lamports": open_cost,
        "open_sale_proceeds_lamports": open_proceeds,
        "cash_lamports": journal.paper_cash_lamports(STARTING_CASH),
        "first_fill": verify_fill(journal, first[0]) if first else None,
        "outcomes": dict(
            db.execute("SELECT result,COUNT(*) FROM pattern_decisions GROUP BY result")
        ),
        "manifest": journal.runtime_state("virtual_run"),
        "campaign": journal.runtime_state("paper_campaign"),
        "exit_monitor": (journal.runtime_state("paper_exit_monitor") or {}).get(
            "last_completed_at"
        ),
    }


@dataclass
class Arm:
    name: Pattern
    settings: Settings
    journal: PatternJournal
    paper: PatternPaper
    next_exit: float = 0.0

    def monitor(self, run_id: str) -> None:
        if time.monotonic() < self.next_exit:
            return
        previous = self.journal.runtime_state("paper_exit_monitor") or {}
        # A failed quote blocks new entries through the ordinary breakers. An absent
        # or overdue monitoring cycle invalidates the continuity of an open position.
        health = paper_exit_monitor_issues(
            {**previous, "last_error": None}, self.settings.paper_exit_interval_seconds
        )
        if any(p["status"] == "open" for p in self.journal.paper_positions()) and (
            "exit_monitor_stale" in health or "exit_monitor_unavailable" in health
        ):
            campaign = self.journal.runtime_state("paper_campaign") or {}
            self.journal.set_runtime_state("paper_campaign", {**campaign, "status": "interrupted"})
        result = run_paper_exit_cycle(
            settings=self.settings, paper=self.paper, journal=self.journal
        )
        self.journal.set_runtime_state(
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
        self.next_exit = time.monotonic() + self.settings.paper_exit_interval_seconds


def settings_for_run(s: Settings, path: Path) -> Settings:
    if not LIVE_EXECUTION_LOCKED or s.live_trading_enabled:
        raise ValueError("Locked paper mode is required")
    s = replace(s, state_path=path, keypair_path=None, paper_starting_lamports=STARTING_CASH)
    costs = (
        s.paper_execution_network_fee_lamports
        + s.paper_execution_priority_fee_lamports
        + s.paper_execution_ata_rent_lamports
    )
    s = replace(s, max_trade_lamports=min(s.max_trade_lamports, max(0, ENTRY_CAP - costs)))
    if paper_swap_input_lamports(s, STARTING_CASH) < 1_000_000:
        raise ValueError("Entry cap cannot cover the frozen risk settings and costs")
    return s


def run(source_path: Path, state: Path) -> None:
    settings = Settings.from_env(Path("/dev/null"))
    run_id = str(uuid.uuid4())
    with ExitStack() as stack:
        source = stack.enter_context(TradeJournal(source_path, readonly=True))
        arms = []
        for name in PATTERNS:
            path = state / (name + ".sqlite3")
            s = settings_for_run(settings, path)
            stack.enter_context(exclusive_worker_lock(path))
            key = Keypair()
            rpc = VirtualRpc(s.rpc_url, key.pubkey())
            stack.callback(rpc.close)
            router = stack.enter_context(VirtualJupiter(s.jupiter_api_key, rpc))
            journal = PatternJournal(path, source, rpc)
            stack.callback(journal.close)
            journal.prepare()
            trading = TradingService(
                settings=s, rpc=rpc, jupiter=router, keypair=key, journal=journal
            )
            paper = PatternPaper(
                settings=s,
                trading=trading,
                jupiter=router,
                journal=journal,
                taker_pubkey=str(key.pubkey()),
            )
            paper.name = name
            paper.entry_hold = CARRIED_BREAKER if name == "breakout_1m" else None
            arms.append(Arm(name, s, journal, paper))

        primary = arms[0].journal
        digest = hashlib.sha256(_freeze(arms[0].settings).encode())
        for module in (__file__, pattern_signals.__file__):
            digest.update(Path(module).read_bytes().replace(b"\r\n", b"\n"))
        freeze = digest.hexdigest()
        existing = primary.runtime_state("virtual_run")
        if existing:
            start = existing["started_at"]
            anchor = existing["anchor"]
        else:
            start = _now()
            latest = source._connection.execute(
                "SELECT rowid,decision_id FROM strategy_decisions ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            anchor = {"rowid": latest[0] if latest else 0, "id": latest[1] if latest else None}
        for arm in arms:
            j = arm.journal
            manifest = {
                "kind": arm.name,
                "memecoin_universe_id": PAPER_UNIVERSE_ID,
                "entry_hold": arm.paper.entry_hold,
                "started_at": start,
                "anchor": anchor,
                "freeze_sha256": freeze,
                "starting_lamports": STARTING_CASH,
                "max_entry_debit_lamports": ENTRY_CAP,
            }
            saved = j.runtime_state("virtual_run")
            if saved and any(saved.get(k) != v for k, v in manifest.items()):
                raise ValueError("Frozen experiment manifest mismatch")
            if not saved:
                j.set_runtime_state("virtual_run", manifest)
            if not j.runtime_state("paper_campaign"):
                j.set_runtime_state(
                    "paper_campaign",
                    {
                        "mode": "forward_paper_only",
                        "memecoin_universe_id": PAPER_UNIVERSE_ID,
                        "status": "active",
                        "started_at": start,
                    },
                )
            if (j.runtime_state("paper_campaign") or {}).get(
                "memecoin_universe_id"
            ) != PAPER_UNIVERSE_ID:
                raise ValueError("Paper campaign universe mismatch")
            j._connection.execute(
                "UPDATE pattern_decisions SET result='interrupted_attempt' WHERE result='pending'"
            )
        assert isinstance(anchor, dict)
        cursor = primary.runtime_state("pattern_cursor") or anchor
        while True:
            for arm in arms:
                arm.monitor(run_id)
            last = cursor["rowid"]
            if last:
                record = source._connection.execute(
                    "SELECT decision_id FROM strategy_decisions WHERE rowid=?", (last,)
                ).fetchone()
                if record is None or record[0] != cursor["id"]:
                    raise ValueError("Source cursor changed")
            rows = source._connection.execute(
                """SELECT rowid,created_at,mint,
                json_extract(evidence_json,'$.decision_cycle_id'),score,evidence_json,decision_id
                FROM strategy_decisions WHERE rowid>? ORDER BY rowid LIMIT 100""",
                (last,),
            ).fetchall()
            for row in rows:
                if (
                    row[3]
                    and json.loads(row[5]).get("market_policy_version") == MARKET_POLICY_VERSION
                ):
                    # Alternate priority when both arms need a quote.
                    for arm in arms if row[0] % 2 else reversed(arms):
                        arm.monitor(run_id)
                        arm.journal.consume(arm.name, row[:-1], arm.settings, arm.paper)
            if rows:
                cursor = {"rowid": rows[-1][0], "id": rows[-1][-1]}
                primary.set_runtime_state("pattern_cursor", cursor)
            time.sleep(2)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["worker", "status"])
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--state", required=True, type=Path)
    args = parser.parse_args()
    if args.mode == "worker":
        run(args.source, args.state)
    else:
        result = {}
        for name in PATTERNS:
            with TradeJournal(args.state / (name + ".sqlite3"), readonly=True) as journal:
                result[name] = report(journal)
        print(json.dumps(result))


if __name__ == "__main__":
    main()
