# Verified Pump launch watch

The paper worker can collect closed one-minute USD candles for new Solana mints before their inclusion in the pinned Solana Meme catalog. This is an observation service. Both paper strategies still require membership of their frozen catalog. An absent catalog entry describes that snapshot only.

Enable `PUMP_LAUNCH_WATCH_ENABLED=true` on the source paper worker with `LIVE_TRADING_ENABLED=false` and a configured `TRADE_STATE_PATH`. The default is off. No new API key or paid feed is required. On the worker, run `python -m memecoin_bot.pump_watch` to read recent launches, evidence signatures, slots, observation times, and candle counts. The separate watch database resides beside the source journal.

Discovery examines already requested, successful, confirmed transactions. One in five ordinary Pump lookup calls samples the official mint authority. Transactions fetched solely through that lookup are kept out of normal candidate discovery. The verifier supports top-level `create` and `create_v2`. It checks the official program, instruction discriminator, exact mint authority, token program, derived bonding curve, matching inner mint initialization and transaction signature. CPI-only launches and transactions missed by the bounded scan may be absent.

The collector also saves matching one-minute bars already fetched by the regular schedule. For additional watch coverage it uses at most one existing budget slot every two minutes. It uses spare capacity first, then a scheduled uncached unclassified one-minute slot. Open holdings, classified tokens, strategy focus pools, decision follow-ups, the independent research pin and higher timeframes are protected. A dedicated watch request has one network attempt and shares the ordinary provider cooldown. Empty responses create no bars. The watch retains original OHLCV with observation time and flags later revisions. Pool, mint and timestamps remain explicit.

Only the newest 32 launches from the past day are considered for dedicated polls. Up to 2,048 launch records and their bars are retained, pruning records older than seven days when new launches arrive. Before changing the worker deployment, wait for flat portfolios and preserve any pending experiment. Disable the flag to stop the watch. Keep its data volume to retain evidence.

Official instruction layouts: https://github.com/pump-fun/pump-public-docs/blob/main/idl/pump.json

## First corrections and eight-candle checks

Run `python -m memecoin_bot.pump_watch_recorder --install` once against an existing paper watch. Omit `--install` for the read-only report. The recorder installs two triggers in the separate watch store. The running collector picks them up on its next write without a restart or another market request. New stores install the recorder automatically. An older worker using the same store continues recording.

Each previously unflagged candle receives a UTC timestamp (integer seconds) when the watch first saves a correction. Repeated changes preserve that timestamp. Earlier flags have unknown detection times and remain undated.

At the end of each successful watch batch the recorder checks the latest eight closed one-minute bars for each observed pool of that mint. The opens must be 60 seconds apart, and the newest open must be at most 180 seconds old. A pool with any known earlier correction is excluded. A correction in the same batch is processed before this check. A later correction preserves the earlier readiness proof, even within the same second. Readiness records are observations only. Counts start at installation and evidence expires with its source launch under the watch retention policy.

Disabling the watch stops new evidence. The recorder is additive, so rolling back the application code while retaining the watch store preserves both the timestamps and the proofs.
