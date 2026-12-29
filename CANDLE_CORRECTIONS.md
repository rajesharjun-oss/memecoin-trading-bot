# First-correction paper research

Set `PAPER_CANDLE_REVISION_CAPTURE=true` on the paper worker to enable recording. It defaults off and requires `LIVE_TRADING_ENABLED=false` and the compiled live lock. Only normally scheduled, successful, noncached one-minute responses are tapped. The tap runs after the journal accepts the response. A bounded queue passes its closed candles to a separate writer. The trading and exit paths never read this research store.

The writer keeps the originally received OHLCV and the new OHLCV only when the receipt time matches the journal's first detected correction. The first reading must precede that second. Later corrections are outside this study. Two same-pool batches in the same second are ambiguous and are excluded. The scope is closed minutes opened within 48 minutes of receipt. The separate store sits alongside the paper journal and is specific to that journal. It retains up to 4,096 batches and prunes batches older than 48 hours on write. The report also applies that time limit when reading. Dropped or failed queued batches are counted on a later successful write. An abrupt process stop can lose pending batches.

Run the read-only report inside the worker:

```sh
docker exec memeops-paper-worker python -m memecoin_bot.revision_replay
```

The JSON lists the first and corrected values, the time they were observed, and matched prior paper evaluations. For each match the replay must reproduce the original one-minute signal and candle-entry verdict. It substitutes only the volumes from the first subsequent correction in that eight-bar window, holding prices, liquidity, and the other three timeframes fixed. It reports changes to the volume score and to the multi-timeframe candle-entry verdict. A later correction cannot substitute for a missing first response. A zero denominator produces an undefined rate.

Each saved evaluation counts once even if several candles changed together. Repeat evaluations of one pool are correlated. The replay is a sensitivity measurement. It cannot establish an executable entry, a filled trade, or profit. The actual strategy still rejects revised bars. To stop collecting, turn the flag off at the next worker maintenance window. Keep the store with its originating journal until the study is complete.
