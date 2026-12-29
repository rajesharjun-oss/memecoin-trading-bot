from pathlib import Path

import pytest
from solders.pubkey import Pubkey

from memecoin_bot import memecoin_universe
from memecoin_bot.constants import WSOL_MINT


def test_catalog_matches_by_full_solana_address() -> None:
    mints = memecoin_universe.classified_mints()
    assert len(mints) == 2161
    assert all(str(Pubkey.from_string(mint)) == mint for mint in mints)
    assert mints["9BB6NFEcjBCtnNLFko2FqVQBq8HHM13kCyYcdQbgpump"] == "fartcoin"
    for other in (
        "9BB6NFEcjBCtnNLFko2FqVQBq8HHM13kCyYcdQbgpumP",
        "8BB6NFEcjBCtnNLFko2FqVQBq8HHM13kCyYcdQbgpump",
        WSOL_MINT,
        "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
        "HZ1JovNiVvGrGNiiYvEozEVgZ58xaU3RKwX8eACQBCt3",
        "FARTCOIN",
    ):
        assert other not in mints


def test_damaged_snapshot_cannot_grant_membership(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    memecoin_universe.classified_mints.cache_clear()
    monkeypatch.setattr(memecoin_universe, "files", lambda _package: tmp_path)
    with pytest.raises(FileNotFoundError):
        memecoin_universe.classified_mints()
    (tmp_path / "solana_meme_catalog.json").write_text(
        '{"members":{"fake":"fake"}}', encoding="utf-8"
    )
    with pytest.raises(ValueError, match="fingerprint"):
        memecoin_universe.classified_mints()
