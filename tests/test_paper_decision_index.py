import sqlite3
from pathlib import Path

from memecoin_bot.forward_performance import summarize_forward_paper
from memecoin_bot.journal import TradeJournal


def test_existing_history_is_indexed_and_report_preserves_every_link(tmp_path: Path) -> None:
    path = tmp_path / "paper.sqlite3"
    with TradeJournal(path) as journal:
        db = journal._connection
        db.execute("DROP INDEX idx_strategy_decisions_paper_position")
        db.executemany(
            "INSERT INTO strategy_decisions VALUES(?, '2026-11-01', ?, 0, 'observe',"
            " '[]', '{}', 'observe', ?)",
            [(str(i), "quiet", None) for i in range(128)]
            + [("a", "mint", "one"), ("b", "other", "one"), ("c", "mint", "two")],
        )
        original = summarize_forward_paper(journal, 1000)
    with TradeJournal(path) as migrated:
        statements: list[str] = []
        db = migrated._connection
        db.set_trace_callback(statements.append)
        assert summarize_forward_paper(migrated, 1000) == original
        db.set_trace_callback(None)
        (query,) = [q for q in statements if "FROM strategy_decisions" in q]
        assert any(
            "idx_strategy_decisions_paper_position" in row[3]
            for row in db.execute("EXPLAIN QUERY PLAN " + query)
        )
        assert sorted(row[0] for row in db.execute(query)) == ["one", "one", "two"]
        db.execute(
            "UPDATE strategy_decisions SET paper_position_id = 'three' WHERE decision_id='0'"
        )
    with TradeJournal(path), sqlite3.connect(path) as connection:
        assert sorted(row[0] for row in connection.execute(query)) == ["one", "one", "three", "two"]
