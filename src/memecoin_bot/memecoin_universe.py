"""Exact Solana mints classified in CoinGecko's Solana Meme category at capture."""

import hashlib
import json
from collections.abc import Mapping
from functools import cache
from importlib.resources import files
from types import MappingProxyType

CATALOG_SHA256 = "95cbc0ac5580a13256bc105e2798ccc2ea21e82863e6c196ba5379bd12bbd047"
PAPER_UNIVERSE_ID = f"coingecko-solana-meme-v1:{CATALOG_SHA256}"


@cache
def classified_mints() -> Mapping[str, str]:
    # Lazy loading keeps exit monitoring independent of the entry catalog.
    resource = files("memecoin_bot").joinpath("solana_meme_catalog.json")
    catalog = json.loads(resource.read_text(encoding="utf-8"))
    canonical = json.dumps(catalog, sort_keys=True, separators=(",", ":")).encode()
    if hashlib.sha256(canonical).hexdigest() != CATALOG_SHA256:
        raise ValueError("Memecoin classification snapshot does not match its fingerprint")
    return MappingProxyType({mint: coin_id for coin_id, mint in catalog["members"].items()})
